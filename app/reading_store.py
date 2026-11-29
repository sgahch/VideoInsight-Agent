"""阅读位置持久化：owner+task 唯一，任务删除级联清理，不触碰 tasks.result/used_at。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import sqlite3
from pathlib import Path

from app.document import build_document
from app.schemas import AnalysisResult, ReadingPosition


_SCHEMA = """
CREATE TABLE IF NOT EXISTS reading_positions (
    owner_scope      TEXT NOT NULL,
    task_id          TEXT NOT NULL,
    document_version TEXT NOT NULL,
    block_id         TEXT NOT NULL,
    seconds          REAL,
    tab              TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (owner_scope, task_id)
);
CREATE TRIGGER IF NOT EXISTS trg_reading_positions_task_delete
AFTER DELETE ON tasks FOR EACH ROW
BEGIN
    DELETE FROM reading_positions WHERE task_id = OLD.task_id;
END;
"""


class ReadingTaskNotFound(Exception):
    """任务不存在或不属于该身份：API 映射 404。"""


class ReadingVersionConflict(Exception):
    """文档版本已变化：API 映射 409。"""


class ReadingValidationError(Exception):
    """非法块或其他校验失败：API 映射 422。"""


def _owner_scope(owner: str | None) -> str:
    return json.dumps(owner)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class ReadingPositionStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def get(self, task_id: str, owner: str | None) -> ReadingPosition | None:
        """读取位置；任务不存在或不属于该身份抛 ReadingTaskNotFound。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT p.task_id, p.document_version, p.block_id, p.seconds, p.tab, p.updated_at"
                " FROM reading_positions p JOIN tasks t ON t.task_id = p.task_id"
                " WHERE p.task_id = ? AND p.owner_scope = ? AND t.client_id IS ?",
                (task_id, _owner_scope(owner), owner),
            ).fetchone()
            if row is None:
                # 区分「没有记录」与「任务不存在/不属于」：任务必须存在且归属一致
                task = conn.execute("SELECT client_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if task is None or task['client_id'] != owner:
                    raise ReadingTaskNotFound('任务不存在。')
                return None
            return ReadingPosition(**dict(row))

    def put(self, task_id: str, owner: str | None, document_version: str,
            block_id: str, seconds: float | None, tab: str) -> ReadingPosition:
        """在单个 BEGIN IMMEDIATE 事务内检查归属／文稿版本／块后写入位置。"""
        scope = _owner_scope(owner)
        if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
            raise ReadingValidationError('seconds 必须是有限的非负数。')
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute(
                    "SELECT client_id, result_json FROM tasks WHERE task_id = ?", (task_id,),
                ).fetchone()
                if row is None or row['client_id'] != owner:
                    raise ReadingTaskNotFound('任务不存在。')
                if not row['result_json']:
                    raise ReadingValidationError('该任务还没有可读文稿。')
                try:
                    result = AnalysisResult.model_validate_json(row['result_json'])
                except Exception as exc:  # noqa: BLE001 - 旧库/损坏文稿明确拒绝，不 500
                    raise ReadingValidationError('该任务文稿无法解析，不能保存位置。') from exc
                document = build_document(task_id, result)
                if document.document_version != document_version:
                    raise ReadingVersionConflict('原文版本已经变化，请重新定位后保存。')
                block = next((b for b in document.blocks if b.id == block_id), None)
                if block is None:
                    raise ReadingValidationError('所选原文块不存在。')
                # 没有对应时间范围时只保存块，不保存虚假播放秒数
                if block.start is None or block.end is None:
                    seconds = None
                updated = _now()
                conn.execute(
                    "INSERT INTO reading_positions (owner_scope, task_id, document_version,"
                    " block_id, seconds, tab, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(owner_scope, task_id) DO UPDATE SET"
                    " document_version=excluded.document_version, block_id=excluded.block_id,"
                    " seconds=excluded.seconds, tab=excluded.tab, updated_at=excluded.updated_at",
                    (scope, task_id, document_version, block_id, seconds, tab, updated),
                )
                conn.commit()
                return ReadingPosition(task_id=task_id, document_version=document_version,
                                       block_id=block_id, seconds=seconds, tab=tab, updated_at=updated)
            except BaseException:
                conn.rollback()
                raise
