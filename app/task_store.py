from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4

from app.config import settings
from app.schemas import AnalysisResult, AnalyzeRequest, TaskRecord, TaskStatus, TaskSummary

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id      TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    request_json TEXT NOT NULL,
    result_json  TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    client_id    TEXT,
    used_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);
CREATE TABLE IF NOT EXISTS task_study (
    task_id TEXT NOT NULL,
    feature TEXT NOT NULL,
    version TEXT NOT NULL,
    content BLOB NOT NULL,
    PRIMARY KEY (task_id, feature)
);
CREATE TRIGGER IF NOT EXISTS remove_task_study AFTER DELETE ON tasks
BEGIN
    DELETE FROM task_study WHERE task_id = OLD.task_id;
END;
"""

# 老库可能没有 client_id 列：启动时执行一次轻量迁移
_MIGRATE_CLIENT_ID = "ALTER TABLE tasks ADD COLUMN client_id TEXT"
_MIGRATE_USED_AT = "ALTER TABLE tasks ADD COLUMN used_at TEXT"
# client_id 索引在迁移完成后创建（避免老库缺列时建索引失败）
_INDEX_CLIENT_ID = "CREATE INDEX IF NOT EXISTS idx_tasks_client ON tasks(client_id)"
_INDEX_CLIENT_HISTORY = "CREATE INDEX IF NOT EXISTS idx_tasks_client_history ON tasks(client_id, created_at)"


class SQLiteTaskStore:
    """SQLite 持久化任务存储，进程重启后任务不丢失。

    与旧 InMemoryTaskStore 保持相同接口（create/get/set_*），
    并新增 list_tasks / delete 以支持历史记录与一键删除。
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                self._migrate_if_needed(conn)
                conn.commit()
            finally:
                conn.close()

    def _migrate_if_needed(self, conn: sqlite3.Connection) -> None:
        """幂等补齐旧库字段，保留已有任务。"""
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        if "client_id" not in columns:
            conn.execute(_MIGRATE_CLIENT_ID)
        if "used_at" not in columns:
            conn.execute(_MIGRATE_USED_AT)
        conn.execute(_INDEX_CLIENT_ID)
        conn.execute(_INDEX_CLIENT_HISTORY)

    def create(
        self, request: AnalyzeRequest, *, task_id: str | None = None, owner_id: str | None = None,
    ) -> TaskRecord:
        now = datetime.now()
        task = TaskRecord(
            task_id=task_id or uuid4().hex,
            status=TaskStatus.queued,
            request=request,
            owner_id=owner_id if owner_id is not None else request.client_id,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO tasks (task_id, status, request_json, result_json, error, created_at, updated_at, client_id)"
                    " VALUES (?, ?, ?, NULL, NULL, ?, ?, ?)",
                    (
                        task.task_id,
                        task.status.value,
                        task.request.model_dump_json(),
                        task.created_at.isoformat(timespec="seconds"),
                        task.updated_at.isoformat(timespec="seconds"),
                        task.owner_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return task

    def adopt_browser_tasks(self, client_id: str, owner_id: str, *, task_id: str | None = None) -> None:
        """Move only this browser's rows. Keep request identities for worker configuration."""
        sql = "UPDATE tasks SET client_id = ? WHERE client_id = ?"
        params = [owner_id, client_id]
        if task_id is not None:
            sql += " AND task_id = ?"
            params.append(task_id)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(sql, params)

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            finally:
                conn.close()
        return self._row_to_task(row) if row else None

    def list_tasks(
        self,
        limit: int = 50,
        status: TaskStatus | None = None,
        client_id: str | None = None,
    ) -> list[TaskRecord]:
        """列出任务，按 client_id **严格**归属过滤。

        无身份（client_id=None）只能看到同样无身份的任务；带身份时只能看到
        自己的任务。两条边都必须严格匹配，否则会同时出现两个不一致的后果：
        「提交时忘带身份 → 任务创建成功但永远列不出来」，以及「无归属任务
        被任意身份读取/删除」。SQLite 里无归属存为 NULL，不能用 `= ?` 比较。
        """
        return [self._row_to_task(row) for row in self._list_rows("*", limit, status, client_id)]

    def list_summaries(
        self,
        limit: int = 50,
        status: TaskStatus | None = None,
        client_id: str | None = None,
    ) -> list[TaskSummary]:
        columns = (
            "task_id, status, request_json, error, created_at, updated_at, used_at, "
            "json_extract(result_json, '$.title') AS title, "
            "json_extract(result_json, '$.media.title') AS media_title"
        )
        return [
            TaskSummary(
                task_id=row["task_id"],
                status=row["status"],
                request=AnalyzeRequest.model_validate_json(row["request_json"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                used_at=row["used_at"],
                title=row["title"] or "",
                media_title=row["media_title"],
                error=row["error"],
            )
            for row in self._list_rows(columns, limit, status, client_id)
        ]

    def _list_rows(
        self, columns: str, limit: int, status: TaskStatus | None, client_id: str | None,
    ) -> list[sqlite3.Row]:
        if client_id is None:
            sql = f"SELECT {columns} FROM tasks WHERE client_id IS NULL"
            params: list[object] = []
        else:
            sql = f"SELECT {columns} FROM tasks WHERE client_id = ?"
            params = [client_id]

        if status is not None:
            sql += " AND status = ?"
            params.append(status.value)

        # created_at 只精确到秒，同秒创建的任务会并列；
        # 用 rowid DESC 兜底，保证历史列表顺序稳定（后创建的排前面）。
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        return rows

    def set_partial_result(self, task_id: str, result: AnalysisResult) -> None:
        self._update(task_id, result=result)

    def read_study(self, task_id: str, version: str, feature: str) -> bytes | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT content FROM task_study WHERE task_id = ? AND version = ? AND feature = ?",
                (task_id, version, feature),
            ).fetchone()
            return row["content"] if row else None

    def list_study_features(self, task_id: str, version: str, prefix: str) -> list[str]:
        with closing(self._connect()) as conn:
            return [row["feature"] for row in conn.execute(
                "SELECT feature FROM task_study WHERE task_id = ? AND version = ? AND feature GLOB ?",
                (task_id, version, prefix + "*"),
            )]

    def read_study_features(self, task_id: str, version: str, prefix: str) -> dict[str, bytes]:
        with closing(self._connect()) as conn:
            return {row["feature"]: row["content"] for row in conn.execute(
                "SELECT feature, content FROM task_study WHERE task_id = ? AND version = ? AND feature GLOB ?",
                (task_id, version, prefix + "*"),
            )}

    def update_study(self, task: TaskRecord, version: str, *, save: dict[str, bytes] | None = None,
                     remove: tuple[str, ...] = (), require: str | None = None,
                     expected: tuple[str, bytes | None] | None = None) -> bool:
        """Update related artifacts together, checking ownership inside the write transaction."""
        from app.study import study_document

        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            owner = conn.execute(
                "SELECT result_json FROM tasks WHERE task_id = ? AND client_id IS ? AND status = 'succeeded'",
                (task.task_id, task.owner_id),
            ).fetchone()
            if owner is None or not owner['result_json']:
                return False
            current = AnalysisResult.model_validate_json(owner['result_json'])
            if study_document(current).version != version:
                return False
            if expected is not None:
                # Compare inside BEGIN IMMEDIATE so concurrent workers cannot lose a review.
                feature, previous = expected
                row = conn.execute(
                    "SELECT content FROM task_study WHERE task_id = ? AND version = ? AND feature = ?",
                    (task.task_id, version, feature),
                ).fetchone()
                if (row[0] if row else None) != previous:
                    return False
            if require and not conn.execute(
                "SELECT 1 FROM task_study WHERE task_id = ? AND version = ? AND feature = ?",
                (task.task_id, version, require),
            ).fetchone():
                return False
            conn.executemany(
                """INSERT INTO task_study (task_id, version, feature, content) VALUES (?, ?, ?, ?)
                   ON CONFLICT (task_id, feature) DO UPDATE SET version = excluded.version, content = excluded.content""",
                ((task.task_id, version, key, content) for key, content in (save or {}).items()),
            )
            conn.executemany("DELETE FROM task_study WHERE task_id = ? AND version = ? AND feature = ?",
                             ((task.task_id, version, key) for key in remove))
            return True

    def save_study(self, task: TaskRecord, version: str, feature: str, content: bytes) -> bool:
        return self.update_study(task, version, save={feature: content})

    def status_counts(self, client_id: str | None) -> dict[str, int]:
        counts = {status.value: 0 for status in TaskStatus}
        clause = "client_id IS NULL" if client_id is None else "client_id = ?"
        params = () if client_id is None else (client_id,)
        with self._lock:
            conn = self._connect()
            try:
                for row in conn.execute(
                    f"SELECT status, COUNT(*) AS total FROM tasks WHERE {clause} GROUP BY status", params
                ):
                    counts[row["status"]] = row["total"]
            finally:
                conn.close()
        return counts

    def queued_for_recovery(self) -> list[TaskRecord]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY created_at, rowid",
                    (TaskStatus.queued.value,),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_task(row) for row in rows]

    def set_running(self, task_id: str) -> None:
        self._update(task_id, status=TaskStatus.running, error=None)

    def set_succeeded(self, task_id: str, result: AnalysisResult) -> None:
        self._update(task_id, status=TaskStatus.succeeded, result=result, error=None)

    def set_failed(self, task_id: str, error: str) -> None:
        self._update(task_id, status=TaskStatus.failed, error=error)

    def mark_used(self, task_id: str, client_id: str | None) -> datetime | None:
        """按严格归属记录首次使用时间，不干扰分析状态或结果更新。"""
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "UPDATE tasks SET used_at = COALESCE(used_at, ?) "
                    "WHERE task_id = ? AND client_id IS ?",
                    (datetime.now().isoformat(), task_id, client_id),
                )
                if not cursor.rowcount:
                    return None
                row = conn.execute("SELECT used_at FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                conn.commit()
                return datetime.fromisoformat(row["used_at"])
            finally:
                conn.close()

    def delete(self, task_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
                conn.commit()
                return cursor.rowcount > 0
            finally:
                conn.close()

    def all_task_ids(self) -> set[str]:
        """库里全部 task_id，供产物回收判断哪些目录已经成了孤儿。"""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT task_id FROM tasks").fetchall()
            finally:
                conn.close()
        return {row["task_id"] for row in rows}

    def task_ids_with_status(self, *statuses: TaskStatus) -> set[str]:
        """指定状态的任务 id 集合（回收中间产物时用来排除仍在跑的任务）。"""
        if not statuses:
            return set()
        placeholders = ", ".join("?" for _ in statuses)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT task_id FROM tasks WHERE status IN ({placeholders})",
                    [status.value for status in statuses],
                ).fetchall()
            finally:
                conn.close()
        return {row["task_id"] for row in rows}

    def delete_terminal_before(self, cutoff: datetime) -> list[str]:
        """Delete terminal tasks last updated before cutoff and return the deleted IDs."""
        expired = "status IN (?, ?) AND updated_at < ?"
        params = (
            TaskStatus.succeeded.value,
            TaskStatus.failed.value,
            cutoff.isoformat(timespec="seconds"),
        )
        deleted_ids: list[str] = []
        with self._lock:
            conn = self._connect()
            try:
                # Acquire the write lock before selecting candidates.
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(f"SELECT task_id FROM tasks WHERE {expired}", params).fetchall()
                for row in rows:
                    task_id = row["task_id"]
                    cursor = conn.execute(
                        f"DELETE FROM tasks WHERE task_id = ? AND {expired}", (task_id, *params)
                    )
                    if cursor.rowcount:
                        deleted_ids.append(task_id)
                conn.commit()
            finally:
                conn.close()
        return deleted_ids

    def _update(self, task_id: str, **updates: object) -> None:
        fields: dict[str, object] = {}
        if "status" in updates:
            fields["status"] = updates["status"].value  # type: ignore[attr-defined]
        if "error" in updates:
            fields["error"] = updates["error"]  # type: ignore[assignment]
        if "result" in updates:
            fields["result_json"] = updates["result"].model_dump_json()  # type: ignore[attr-defined]
        fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [task_id]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE tasks SET {assignments} WHERE task_id = ?", values)
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        request = AnalyzeRequest.model_validate_json(row["request_json"])
        result = None
        if row["result_json"]:
            result = AnalysisResult.model_validate_json(row["result_json"])
        return TaskRecord(
            task_id=row["task_id"],
            status=TaskStatus(row["status"]),
            request=request,
            owner_id=row["client_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            used_at=datetime.fromisoformat(row["used_at"]) if row["used_at"] else None,
            result=result,
            error=row["error"],
        )


task_store = SQLiteTaskStore(settings.db_path)
