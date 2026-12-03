from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from crawler_service.engines import ENGINES

PLATFORMS = {"dy": "抖音", "ks": "快手", "bili": "B站", "xhs": "小红书"}
DOMAINS = {"dy": {"douyin.com", "www.douyin.com", "v.douyin.com", "m.douyin.com"}, "ks": {"kuaishou.com", "www.kuaishou.com", "v.kuaishou.com", "v.gifshow.com"}, "bili": {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}, "xhs": {"xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com", "www.xhslink.com"}}
CommentSort = Literal["collected", "likes", "newest"]
CommentScope = Literal["all", "roots", "replies"]


def comment_timestamp(value) -> float | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        stamp = float(value)
        if stamp >= 100_000_000_000:
            stamp /= 1000
        return stamp if math.isfinite(stamp) and stamp > 0 else None
    except (ValueError, TypeError):
        try:
            date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return None


def platform_for_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("请填写四个平台的有效视频链接。")
    for platform, domains in DOMAINS.items():
        if parsed.hostname in domains:
            return platform
    raise ValueError("目前支持抖音、快手、B站和小红书。")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, owner TEXT NOT NULL, url TEXT NOT NULL,
                    platform TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL, updated REAL NOT NULL, pages INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS comments(job_id TEXT NOT NULL, id TEXT NOT NULL, parent TEXT,
                    root TEXT, content TEXT NOT NULL, nickname TEXT, likes INTEGER NOT NULL DEFAULT 0,
                    created TEXT, PRIMARY KEY(job_id,id));
                CREATE INDEX IF NOT EXISTS comments_job_root ON comments(job_id,root);
                CREATE TABLE IF NOT EXISTS checkpoints(job_id TEXT NOT NULL, stream TEXT NOT NULL,
                    cursor TEXT NOT NULL, done INTEGER NOT NULL, PRIMARY KEY(job_id,stream));
                CREATE TABLE IF NOT EXISTS capture_reports(job_id TEXT PRIMARY KEY, report TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS crawl_reports(job_id TEXT PRIMARY KEY, report TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS bilibili_threads(job_id TEXT NOT NULL,root_id TEXT NOT NULL,expected INTEGER,
                    PRIMARY KEY(job_id,root_id));
            """)
            if "engine" not in {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN engine TEXT NOT NULL DEFAULT 'mediacrawler'")
            if "source" not in {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN source TEXT")
            if "pictures" not in {r["name"] for r in db.execute("PRAGMA table_info(comments)")}:
                db.execute("ALTER TABLE comments ADD COLUMN pictures TEXT NOT NULL DEFAULT '[]'")
            if "created_ts" not in {r["name"] for r in db.execute("PRAGMA table_info(comments)")}:
                db.execute("ALTER TABLE comments ADD COLUMN created_ts REAL")
                for row in db.execute("SELECT rowid,created FROM comments"):
                    db.execute("UPDATE comments SET created_ts=? WHERE rowid=?", (comment_timestamp(row["created"]), row["rowid"]))
            db.execute("CREATE INDEX IF NOT EXISTS comments_job_likes ON comments(job_id,likes DESC,created_ts DESC,id)")
            db.execute("CREATE INDEX IF NOT EXISTS comments_job_time ON comments(job_id,created_ts DESC,id)")
            # Older API jobs saved rcount only in reply checkpoints. Backfill missing
            # manifests without replacing counts observed by a newer collection run.
            historical = db.execute("""SELECT c.job_id,c.id,p.cursor FROM comments c
                JOIN jobs j ON j.id=c.job_id
                LEFT JOIN bilibili_threads t ON t.job_id=c.job_id AND t.root_id=c.id
                LEFT JOIN checkpoints p ON p.job_id=c.job_id AND p.stream='bili_api:v1:reply:'||c.id
                WHERE c.root IS NULL AND j.platform='bili' AND j.engine='bilibili_api'
                    AND COALESCE(j.source,'')<>'local-browser' AND t.root_id IS NULL""").fetchall()
            for row in historical:
                try:
                    cursor = json.loads(row["cursor"]) if row["cursor"] else None
                except (ValueError, TypeError):
                    cursor = None
                expected = cursor.get("expected") if isinstance(cursor, dict) else None
                if type(expected) is not int or not 0 <= expected <= 9223372036854775807:
                    expected = None
                db.execute("INSERT OR IGNORE INTO bilibili_threads VALUES(?,?,?)",
                           (row["job_id"], row["id"], expected))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, owner: str, url: str, *, reuse_active: bool = True, engine: str = "mediacrawler", source: str | None = None) -> dict:
        platform = platform_for_url(url)
        if engine not in ENGINES or (platform != "bili" and engine != "mediacrawler"):
            raise ValueError("该平台不支持指定的评论引擎。")
        if source not in (None, "local-browser"):
            raise ValueError("无效的评论来源。")
        with self.connect() as db:
            # Serialize lookup + insertion across API threads as well as processes.
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("SELECT id FROM jobs WHERE owner=? AND url=? AND status IN ('queued','running') AND COALESCE(source,'')<>'local-browser'", (owner, url)).fetchone()
            if active and reuse_active:
                return self.job(active["id"], owner)
            job_id = uuid4().hex
            now = time.time()
            db.execute("INSERT INTO jobs(id,owner,url,platform,status,created,updated,engine,source) VALUES(?,?,?,?,?,?,?,?,?)", (job_id, owner, url, platform, "queued", now, now, engine, source))
        return self.job(job_id, owner)

    def job(self, job_id: str, owner: str | None = None) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?" + (" AND owner=?" if owner is not None else ""), (job_id, owner) if owner is not None else (job_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            if result.get("source") is None:
                result.pop("source", None)
            counts = db.execute("SELECT COUNT(*) total,SUM(CASE WHEN root IS NULL THEN 1 ELSE 0 END) roots FROM comments WHERE job_id=?", (job_id,)).fetchone()
            result.update(total=counts["total"], roots=counts["roots"] or 0, replies=counts["total"] - (counts["roots"] or 0))
            capture = db.execute("SELECT report FROM capture_reports WHERE job_id=?", (job_id,)).fetchone()
            if capture:
                result["capture_report"] = json.loads(capture["report"])
                result["source"] = "local-browser"
            crawl = db.execute("SELECT report FROM crawl_reports WHERE job_id=?", (job_id,)).fetchone()
            if crawl:
                result["crawl_report"] = json.loads(crawl["report"])
            return result

    def list_jobs(self, owner: str) -> list[dict]:
        with self.connect() as db:
            ids = [r["id"] for r in db.execute("SELECT id FROM jobs WHERE owner=? ORDER BY created DESC LIMIT 50", (owner,))]
        return [self.job(job_id, owner) for job_id in ids]

    def status(self, job_id: str, status: str, message: str = "", *, expected: tuple[str, ...] | None = None) -> bool:
        with self.connect() as db:
            condition = " AND status IN (" + ",".join("?" for _ in expected) + ")" if expected is not None else ""
            return bool(db.execute("UPDATE jobs SET status=?,message=?,updated=? WHERE id=?" + condition,
                                   (status, message[:1000], time.time(), job_id, *(expected or ()))).rowcount)

    def checkpoint(self, job_id: str, stream: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT cursor,done FROM checkpoints WHERE job_id=? AND stream=?", (job_id, stream)).fetchone()
        return {"cursor": json.loads(row["cursor"]), "done": bool(row["done"])} if row else {"cursor": None, "done": False}

    def save_checkpoint(self, job_id: str, stream: str, cursor, done: bool, *, expected: tuple[str, ...] | None = None) -> bool:
        with self.connect() as db:
            condition = " AND status IN (" + ",".join("?" for _ in expected) + ")" if expected is not None else ""
            # Take the write lock and recheck status in the same transaction as the cursor.
            if not db.execute("UPDATE jobs SET pages=pages+1,updated=? WHERE id=?" + condition,
                              (time.time(), job_id, *(expected or ()))).rowcount:
                return False
            db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?)", (job_id, stream, json.dumps(cursor), int(done)))
            return True

    def save(self, job_id: str, rows: list[dict], *, strict_relations: bool = False, discovered_replies: dict | None = None):
        with self.connect() as db:
            if strict_relations:
                db.execute("BEGIN IMMEDIATE")
                roles = {}
                for row in rows:
                    cid, root = row["comment_id"], row.get("root_comment_id")
                    if row.get("parent_comment_id") == cid or root == cid:
                        raise ValueError("评论回复关系自指。")
                    existing = db.execute("SELECT root FROM comments WHERE job_id=? AND id=?", (job_id, cid)).fetchone()
                    if (existing and existing["root"] != root) or (cid in roles and roles[cid] != root):
                        raise ValueError("评论所属根发生冲突。")
                    roles[cid] = root
            db.executemany("INSERT INTO comments(job_id,id,parent,root,content,nickname,likes,created,pictures,created_ts) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id,id) DO UPDATE SET parent=CASE WHEN excluded.root IS NULL AND comments.root IS NOT NULL THEN comments.parent ELSE excluded.parent END,root=COALESCE(excluded.root,comments.root),content=excluded.content,nickname=excluded.nickname,likes=excluded.likes,created=excluded.created,pictures=excluded.pictures,created_ts=excluded.created_ts", [(job_id, r["comment_id"], r.get("parent_comment_id"), r.get("root_comment_id"), r.get("content") or "", r.get("author_nickname"), r.get("like_count") or 0, str(r.get("create_time") or ""), json.dumps(r.get("pictures") or [], ensure_ascii=False), comment_timestamp(r.get("create_time"))) for r in rows])
            if discovered_replies is not None:
                db.executemany("INSERT INTO bilibili_threads VALUES(?,?,?) ON CONFLICT(job_id,root_id) DO UPDATE SET expected=excluded.expected",
                               [(job_id, root, count) for root, count in discovered_replies.items()])

    def bilibili_threads(self, job_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT c.id,t.expected FROM comments c LEFT JOIN bilibili_threads t ON t.job_id=c.job_id AND t.root_id=c.id WHERE c.job_id=? AND c.root IS NULL", (job_id,)).fetchall()
        return [dict(row) for row in rows]

    def requeue(self, job_id: str, *, rescan: bool = False) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not rescan:
                # An unknown historical count cannot be repaired by resuming past
                # that root. An explicit retry must revisit it using the same engine.
                rescan = db.execute("""SELECT 1 FROM jobs j JOIN comments c ON c.job_id=j.id
                    LEFT JOIN bilibili_threads t ON t.job_id=c.job_id AND t.root_id=c.id
                    WHERE j.id=? AND j.engine='bilibili_api' AND c.root IS NULL
                        AND t.expected IS NULL LIMIT 1""", (job_id,)).fetchone() is not None
            if not db.execute("UPDATE jobs SET status='queued',message=?,updated=? WHERE id=? AND status NOT IN ('queued','running','completed')",
                              ("从时间排序起点重新核对，已有评论保留并去重。" if rescan else "从已保存的翻页位置继续。", time.time(), job_id)).rowcount:
                return False
            if rescan:
                db.execute("DELETE FROM checkpoints WHERE job_id=? AND stream='bili_api:v1:roots:time'", (job_id,))
            return True

    def save_capture_report(self, job_id: str, report: dict):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO capture_reports VALUES(?,?)", (job_id, json.dumps(report, ensure_ascii=False)))

    def save_crawl_report(self, job_id: str, report: dict):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO crawl_reports VALUES(?,?)", (job_id, json.dumps(report, ensure_ascii=False)))

    def checkpoints(self, job_id: str, prefix: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT stream,cursor,done FROM checkpoints WHERE job_id=? AND substr(stream,1,?)=?", (job_id, len(prefix), prefix)).fetchall()
        return [{"stream": row["stream"], "cursor": json.loads(row["cursor"]), "done": bool(row["done"])} for row in rows]

    @staticmethod
    def comment_filter(job_id: str, scope: CommentScope, root_id: str | None, comment_id: str | None = None):
        if scope not in {"all", "roots", "replies"}:
            raise ValueError("无效的评论范围。")
        where, params = "c.job_id=?", [job_id]
        if scope != "all":
            where += " AND c.root IS " + ("NULL" if scope == "roots" else "NOT NULL")
        if root_id is not None:
            where += " AND c.root=?"
            params.append(root_id)
        if comment_id is not None:
            where += " AND c.id=?"
            params.append(comment_id)
        return where, params

    def comment_count(self, job_id: str, *, scope: CommentScope = "all", root_id: str | None = None,
                      comment_id: str | None = None) -> int:
        where, params = self.comment_filter(job_id, scope, root_id, comment_id)
        with self.connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM comments c WHERE {where}", params).fetchone()[0]

    def comments(self, job_id: str, offset: int = 0, limit: int = 100, *,
                 sort: CommentSort = "collected", scope: CommentScope = "all",
                 root_id: str | None = None, top: int | None = None, comment_id: str | None = None) -> list[dict]:
        orders = {"collected": "c.rowid", "likes": "c.likes DESC,c.created_ts DESC,c.id",
                  "newest": "c.created_ts DESC,c.id"}
        if sort not in orders:
            raise ValueError("无效的评论排序。")
        offset = max(0, offset)
        limit = max(0, min(limit, top - offset)) if top is not None else max(0, limit)
        where, params = self.comment_filter(job_id, scope, root_id, comment_id)
        with self.connect() as db:
            rows = db.execute(f"""SELECT c.*,
                CASE WHEN c.root IS NULL THEN
                    (SELECT COUNT(*) FROM comments r WHERE r.job_id=c.job_id AND r.root=c.id)
                ELSE 0 END reply_count
                FROM comments c WHERE {where} ORDER BY {orders[sort]} LIMIT ? OFFSET ?""",
                [*params, limit, offset]).fetchall()
        return [{"comment_id": r["id"], "parent_comment_id": r["parent"], "root_comment_id": r["root"], "content": r["content"], "author_nickname": r["nickname"], "like_count": r["likes"], "create_time": r["created"], "pictures": json.loads(r["pictures"]), "reply_count": r["reply_count"]} for r in rows]

    def recover(self):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='interrupted',message='服务已重启，已保存评论和翻页位置，点击继续抓取。' WHERE status IN ('queued','running')")
