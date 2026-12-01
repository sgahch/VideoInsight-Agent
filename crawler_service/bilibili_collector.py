"""Time-only Bilibili traversal with durable per-page/per-thread checkpoints."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from crawler_service.bilibili_client import BilibiliError, classify_error, parse_cookie_str
from crawler_service.engines import BILIBILI_API_VERSION, WORKER_STATES
from crawler_service.pagination import normalize

ROOT_STREAM = "bili_api:v1:roots:time"
REPLY_PREFIX = "bili_api:v1:reply:"
logger = logging.getLogger(__name__)


class Stopped(Exception):
    pass


def integer(value, *, positive=False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isascii() or not str(value).isdigit():
        raise BilibiliError("malformed")
    result = int(value)
    if positive and result == 0:
        raise BilibiliError("malformed")
    return result


def identifier(value) -> str:
    integer(value, positive=True)
    return str(value)


def normalized(item, root=None) -> dict:
    if not isinstance(item, dict) or not isinstance(item.get("content"), dict) or not isinstance(item.get("member"), dict):
        raise BilibiliError("malformed")
    cid = identifier(item.get("rpid_str") or item.get("rpid"))
    parent = item.get("parent_str") or item.get("parent")
    declared_root = item.get("root_str") or item.get("root")
    parent = identifier(parent) if parent not in (None, "", 0, "0") else None
    declared_root = identifier(declared_root) if declared_root not in (None, "", 0, "0") else None
    if (not root and (parent or declared_root)) or (root and (cid == root or (declared_root and declared_root != root))):
        raise BilibiliError("malformed")
    message = item["content"].get("message")
    if not isinstance(message, str) or not isinstance(item["member"].get("uname", ""), str):
        raise BilibiliError("malformed")
    raw = {**item, "rpid": cid, "parent": parent}
    row = normalize("bili", raw, root)
    pictures = item["content"].get("pictures") or []
    if not isinstance(pictures, list):
        raise BilibiliError("malformed")
    row["pictures"] = []
    for picture in pictures:
        url = picture.get("img_src") if isinstance(picture, dict) else picture
        if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
            continue
        try:
            parsed = urlsplit(url)
            if (parsed.scheme in {"https", "http"} and not parsed.username and not parsed.password
                    and parsed.port in (None, 80, 443) and parsed.hostname
                    and (parsed.hostname == "hdslb.com" or parsed.hostname.endswith(".hdslb.com"))):
                row["pictures"].append(url)
        except ValueError:
            continue
    return row


def items(value) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise BilibiliError("malformed")
    return value


def signature(values) -> str:
    return hashlib.sha256("\n".join(sorted(values)).encode()).hexdigest()


class BilibiliCollector:
    def __init__(self, store, job, client, *, interval=2, timeout=20, total_timeout=24 * 60 * 60, sleep=asyncio.sleep):
        self.store, self.job, self.client = store, job, client
        self.job_id = job["id"]
        self.interval, self.timeout, self.total_timeout, self.sleep = interval, timeout, total_timeout, sleep
        self.started = time.monotonic()
        self.first_data = None
        self.displayed_total, self.displayed_at = None, None
        self.calls, self.received, self.error_kind = 0, 0, None
        self.active_stream = ROOT_STREAM
        self.pending_streams = set()

    def check_active(self):
        current = self.store.job(self.job_id)
        if not current or current["status"] not in WORKER_STATES or current.get("source") == "local-browser":
            raise Stopped()

    def progress(self, phase):
        self.check_active()
        self.store.status(self.job_id, "running", f"bilibili_api：{phase}，评论和回复逐页保存。", expected=WORKER_STATES)

    async def call(self, method, *args):
        for attempt in range(3):
            self.check_active()
            await self.sleep(self.interval)
            self.check_active()
            self.calls += 1
            try:
                return await asyncio.wait_for(method(*args), timeout=self.timeout)
            except Exception as exc:
                error = classify_error(exc)
                if error.kind != "network" or attempt == 2:
                    raise error from None
                await self.sleep(max(2 ** (attempt + 1), error.retry_after))
        raise AssertionError("unreachable")

    def save(self, raw_items, root=None):
        rows, discovered = [], {}
        try:
            for raw in items(raw_items):
                row = normalized(raw, root)
                rows.append(row)
                if root is None:
                    discovered[row["comment_id"]] = None
                    discovered[row["comment_id"]] = integer(raw.get("rcount"))
        finally:
            # A malformed row must not discard the valid rows preceding it.
            if rows:
                try:
                    self.store.save(self.job_id, rows, strict_relations=True,
                                    discovered_replies=discovered if root is None else None)
                except ValueError:
                    raise BilibiliError("malformed") from None
                self.received += len(rows)
                if self.first_data is None:
                    self.first_data = time.monotonic() - self.started
        return rows

    def checkpoint(self, stream, cursor, done):
        if not self.store.save_checkpoint(self.job_id, stream, cursor, done, expected=WORKER_STATES):
            raise Stopped()

    async def replies(self, aid, raw, root):
        self.active_stream = stream = REPLY_PREFIX + root
        self.save(raw.get("replies"), root)
        self.check_active()
        expected = integer(raw.get("rcount"))
        state = self.store.checkpoint(self.job_id, stream)
        cursor = state["cursor"] or {}
        if not isinstance(cursor, dict):
            raise BilibiliError("malformed")
        if cursor.get("expected") != expected or state["done"]:
            # rcount 变化或上一轮已标记完成：平台内容可能已被替换（同 rcount 的删+增），
            # 断点重跑时从头复核，避免漏掉新回复或沿用已删回复却按完成收尾。
            cursor = {"next_page": 1, "expected": expected, "seen": []}
        if expected == 0:
            if self.store.comment_count(self.job_id, scope="replies", root_id=root):
                raise BilibiliError("count")
            self.checkpoint(stream, {"next_page": 1, "expected": 0, "seen": []}, True)
            return
        page = integer(cursor.get("next_page", 1), positive=True)
        if page > 1 and "traversed" not in cursor:
            page, cursor = 1, {"seen": []}
        seen = list(cursor.get("seen", []))
        traversed = set(cursor.get("traversed", []))
        previous_size = cursor.get("size")
        while True:
            self.progress("核对回复")
            data = await self.call(self.client.replies, aid, root, page)
            if not isinstance(data, dict) or "replies" not in data:
                raise BilibiliError("malformed")
            rows = self.save(data["replies"], root)
            self.check_active()
            meta = data.get("page")
            if not isinstance(meta, dict):
                raise BilibiliError("malformed")
            num, size, count = integer(meta.get("num"), positive=True), integer(meta.get("size"), positive=True), integer(meta.get("count"))
            if num != page or size > 20 or len(rows) > size:
                raise BilibiliError("malformed")
            if count != expected or not rows:
                raise BilibiliError("count")
            expected_length = min(size, max(0, count - (num - 1) * size))
            page_ids = {row["comment_id"] for row in rows}
            if (len(rows) != expected_length or len(page_ids) != len(rows)
                    or traversed.intersection(page_ids) or (previous_size is not None and size != previous_size)):
                raise BilibiliError("count")
            traversed.update(page_ids)
            previous_size = size
            digest = signature(row["comment_id"] for row in rows)
            if digest in seen:
                raise BilibiliError("pagination")
            seen.append(digest)
            done = num * size >= count
            actual = self.store.comment_count(self.job_id, scope="replies", root_id=root)
            if actual > expected or (done and (actual != expected or len(traversed) != expected)):
                raise BilibiliError("count")
            self.checkpoint(stream, {"next_page": page + 1, "expected": expected, "seen": seen,
                                     "size": size, "traversed": sorted(traversed)}, done)
            if done:
                return
            page += 1

    @staticmethod
    def pinned(value):
        if value is None:
            return []
        if isinstance(value, dict):
            if "rpid" in value or "rpid_str" in value:
                return [value]
            return [row for child in value.values() for row in BilibiliCollector.pinned(child)]
        if isinstance(value, list):
            return [row for child in value for row in BilibiliCollector.pinned(child)]
        raise BilibiliError("malformed")

    async def roots(self, aid):
        state = self.store.checkpoint(self.job_id, ROOT_STREAM)
        if state["done"]:
            return
        cursor = state["cursor"] or {"offset": "", "offsets": [], "pages": []}
        if not isinstance(cursor, dict) or not isinstance(cursor.get("offset"), str):
            raise BilibiliError("malformed")
        offset, visited, pages = cursor["offset"], list(cursor.get("offsets", [])), list(cursor.get("pages", []))
        first = True
        while True:
            self.active_stream = ROOT_STREAM
            self.progress("按时间遍历一级评论")
            before = self.store.comment_count(self.job_id, scope="roots")
            data = await self.call(self.client.roots, aid, "time", offset)
            if not isinstance(data, dict) or "replies" not in data:
                raise BilibiliError("malformed")
            raw = list(items(data["replies"]))
            if offset == "":
                raw.extend(items(data.get("top_replies")))
                raw.extend(self.pinned(data.get("top")))
            rows = self.save(raw)
            self.check_active()
            meta = data.get("cursor")
            if not isinstance(meta, dict) or type(meta.get("is_end")) is not bool:
                raise BilibiliError("malformed")
            done = meta["is_end"]
            pagination = meta.get("pagination_reply")
            next_offset = pagination.get("next_offset") if isinstance(pagination, dict) else None
            if not done and (not isinstance(next_offset, str) or not next_offset or not rows):
                raise BilibiliError("malformed")
            digest = signature(row["comment_id"] for row in rows)
            if rows and (digest in pages or (not first and before == self.store.comment_count(self.job_id, scope="roots"))):
                raise BilibiliError("pagination")
            # Cursor loops are invalid even if a changing comment section returns new IDs.
            if not done and signature([next_offset]) in {*visited, signature([offset])}:
                raise BilibiliError("pagination")
            unique = {}
            for item, row in zip(raw, rows):
                root = row["comment_id"]
                if root in unique and unique[root].get("rcount") != item.get("rcount"):
                    raise BilibiliError("count")
                if root in unique:
                    item = {**item, "replies": [*items(unique[root].get("replies")), *items(item.get("replies"))]}
                unique[root] = item
            self.pending_streams.update(REPLY_PREFIX + root for root in unique)
            for root, item in unique.items():
                await self.replies(aid, item, root)
                self.pending_streams.discard(REPLY_PREFIX + root)
            visited.append(signature([offset]))
            pages.append(digest)
            # All replies succeeded. A crash before this commit replays this root page.
            self.active_stream = ROOT_STREAM
            self.checkpoint(ROOT_STREAM, {"offset": next_offset if not done else offset, "offsets": visited, "pages": pages}, done)
            logger.info("engine=bilibili_api phase=page pages=%d elapsed=%.3f", len(pages), time.monotonic() - self.started)
            if done:
                return
            offset, first = next_offset, False

    def report(self):
        job = self.store.job(self.job_id)
        root_end = self.store.checkpoint(self.job_id, ROOT_STREAM)["done"]
        pending = [r["stream"] for r in self.store.checkpoints(self.job_id, "bili_api:v1:") if not r["done"]]
        pending = sorted(set(pending) | self.pending_streams)
        for thread in self.store.bilibili_threads(self.job_id):
            stream = REPLY_PREFIX + thread["id"]
            checkpoint = self.store.checkpoint(self.job_id, stream)
            expected = thread["expected"]
            if (expected is None or not checkpoint["done"] or (checkpoint["cursor"] or {}).get("expected") != expected
                    or self.store.comment_count(self.job_id, scope="replies", root_id=thread["id"]) != expected):
                if stream not in pending:
                    pending.append(stream)
        if not root_end and ROOT_STREAM not in pending:
            pending.append(ROOT_STREAM)
        if self.error_kind and self.active_stream not in pending:
            pending.append(self.active_stream)
        gap = self.displayed_total - job["total"] if self.displayed_total is not None else None
        return {"engine": "bilibili_api", "library_version": BILIBILI_API_VERSION, "order": "time",
                "scope": "本轮抓取期间该账号可访问、接口实际返回的评论；非冻结快照。",
                "roots_end": root_end, "roots": job["roots"], "replies": job["replies"], "total": job["total"],
                "displayed_total": self.displayed_total, "displayed_at": self.displayed_at, "displayed_gap": gap,
                "unfinished_streams": pending, "error_kind": self.error_kind, "collector_calls": self.calls,
                "received_rows": self.received, "deduplicated_rows": max(0, self.received - (job["total"] - self.initial_total)),
                "first_data_seconds": self.first_data, "elapsed_seconds": round(time.monotonic() - self.started, 3),
                "accessible_scope_verified": root_end and not pending and gap in (None, 0) and not self.error_kind}

    async def run(self):
        self.initial_total = self.store.job(self.job_id)["total"]
        try:
            self.check_active()
            async with asyncio.timeout(self.total_timeout):
                self.progress("校验当前账号登录")
                valid = await self.call(self.client.validate)
                if valid is False:
                    raise BilibiliError("login")
                if valid is not True:
                    raise BilibiliError("malformed")
                self.progress("解析视频信息")
                info = await self.call(self.client.info, self.job["url"])
                if not isinstance(info, dict):
                    raise BilibiliError("malformed")
                aid = integer(info.get("aid"), positive=True)
                stat = info.get("stat")
                if isinstance(stat, dict) and stat.get("reply") is not None:
                    self.displayed_total = integer(stat["reply"])
                    self.displayed_at = datetime.now(timezone.utc).isoformat()
                await self.roots(aid)
                # Root pages can change after a crash; the durable manifest remains authoritative
                # about every discovered thread that still needs verification.
                for thread in self.store.bilibili_threads(self.job_id):
                    state = self.store.checkpoint(self.job_id, REPLY_PREFIX + thread["id"])
                    if thread["expected"] is None:
                        raise BilibiliError("count")
                    if not state["done"] or (state["cursor"] or {}).get("expected") != thread["expected"]:
                        await self.replies(aid, {"rcount": thread["expected"]}, thread["id"])
                report = self.report()
                if report["unfinished_streams"]:
                    raise BilibiliError("count")
                if report["displayed_gap"] not in (None, 0):
                    self.store.status(self.job_id, "partial", f"本轮接口已至末页；显示 {self.displayed_total} 条，已入库 {report['total']} 条，差额 {report['displayed_gap']} 条，原因未确认，尚未核对完整。", expected=WORKER_STATES)
                else:
                    self.store.status(self.job_id, "completed", f"本轮时间排序及回复接口已遍历到末页；一级 {report['roots']} 条、回复 {report['replies']} 条。范围为本轮账号可访问内容，非平台全部评论保证。", expected=WORKER_STATES)
        except Stopped:
            pass
        except asyncio.CancelledError:
            self.store.status(self.job_id, "interrupted", "采集已中断，评论和断点已保留。", expected=WORKER_STATES)
            raise
        except Exception as exc:
            error = BilibiliError("timeout") if isinstance(exc, TimeoutError) else classify_error(exc)
            self.error_kind = error.kind
            job = self.store.job(self.job_id)
            status = "needs_login" if error.kind == "login" else "partial" if job["total"] else "blocked" if error.kind in {"restricted", "limit", "malformed", "pagination", "count", "dependency"} else "failed"
            self.store.status(self.job_id, status, str(error) + " 已提交的数据和断点保留。", expected=WORKER_STATES)
            logger.info("engine=bilibili_api phase=stopped kind=%s elapsed=%.3f", error.kind, time.monotonic() - self.started)
        finally:
            self.store.save_crawl_report(self.job_id, self.report())
        return self.store.job(self.job_id)


async def run(store, job, cookies):
    from crawler_service.bilibili_client import BilibiliClient
    if not parse_cookie_str(cookies)["sessdata"]:
        store.status(job["id"], "needs_login", str(BilibiliError("login")), expected=WORKER_STATES)
        return
    client = None
    try:
        client = BilibiliClient(cookies)
        return await BilibiliCollector(store, job, client).run()
    except Exception as exc:
        error = classify_error(exc)
        current = store.job(job["id"])
        store.status(job["id"], "partial" if current["total"] else "blocked", str(error), expected=WORKER_STATES)
    finally:
        if client:
            await client.aclose()
