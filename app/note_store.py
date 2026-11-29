"""笔记存储：快照独立于任务，幂等操作防重放，乐观 revision 防覆盖。"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from app.document import DocumentVersionConflict, build_document, document_version, resolve_anchor
from app.note_schemas import Note, NoteCreate, NotePage
from app.schemas import AnalysisResult


_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    note_id                 TEXT PRIMARY KEY,
    owner_scope             TEXT NOT NULL,
    source_task_id          TEXT NOT NULL,
    document_version        TEXT NOT NULL,
    source_title            TEXT NOT NULL DEFAULT '',
    source_url              TEXT NOT NULL DEFAULT '',
    source_kind             TEXT NOT NULL,
    source_blocks_snapshot  TEXT NOT NULL DEFAULT '[]',
    answer_excerpt          TEXT NOT NULL DEFAULT '',
    title                   TEXT NOT NULL,
    body                    TEXT NOT NULL,
    revision                INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_owner_updated ON notes(owner_scope, updated_at, note_id);
CREATE INDEX IF NOT EXISTS idx_notes_owner_task ON notes(owner_scope, source_task_id);
CREATE TABLE IF NOT EXISTS note_create_operations (
    owner_scope     TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,
    note_id         TEXT NOT NULL,
    PRIMARY KEY (owner_scope, idempotency_key)
);
"""


class NoteNotFound(Exception):
    """笔记不存在或不属于该身份：API 映射 404。"""


class NoteValidationError(Exception):
    """非法内容或参数：API 映射 422。"""


class NoteConflict(Exception):
    """幂等键内容不一致、版本过期或删除后重放：API 映射 409。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _scope(owner: str | None) -> str:
    return json.dumps(owner)


def _fingerprint(source_task_id: str, request: NoteCreate, document_version: str) -> str:
    payload = [source_task_id, document_version, request.source_kind, request.anchor.model_dump() if request.anchor else None,
               request.answer_excerpt, request.title, request.body]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


class NoteStore:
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

    def create(self, source_task_id: str, owner: str | None, request: NoteCreate) -> tuple[Note, bool]:
        scope = _scope(owner)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute(
                    "SELECT fingerprint, note_id FROM note_create_operations"
                    " WHERE owner_scope = ? AND idempotency_key = ?",
                    (scope, request.idempotency_key),
                ).fetchone()
                if row is not None:
                    # 幂等重放：指纹按请求自身版本比对；不同内容 409；已删除不复活
                    stored = conn.execute(
                        "SELECT * FROM notes WHERE note_id = ? AND owner_scope = ?",
                        (row['note_id'], scope),
                    ).fetchone()
                    if stored is None:
                        raise NoteConflict('该笔记已删除，不能重放旧请求键。')
                    request_version = (request.anchor.document_version if request.anchor
                                       else stored['document_version'])
                    if row['fingerprint'] != _fingerprint(source_task_id, request, request_version):
                        raise NoteConflict('相同请求键已有不同内容。')
                    conn.commit()
                    return (self._row_to_note(conn, stored), False)
                task = conn.execute(
                    "SELECT client_id, result_json, status FROM tasks WHERE task_id = ?",
                    (source_task_id,),
                ).fetchone()
                if task is None or task['client_id'] != owner:
                    raise NoteNotFound('任务不存在。')
                try:
                    result = AnalysisResult.model_validate_json(task['result_json'])
                except Exception as exc:  # noqa: BLE001 - 旧库/损坏文稿明确拒绝，不 500
                    raise NoteValidationError('该任务文稿无法解析，不能创建笔记。') from exc
                complete = bool(result.transcript.strip()) and (
                    task['status'] == 'succeeded'
                    or result.diagnostics.get('transcript_complete') is True)
                if not complete:
                    raise NoteValidationError('该任务尚无完整可读的逐字稿。')
                current_version = document_version(result)
                snapshot = []
                if request.source_kind == 'transcript':
                    if request.anchor is None:
                        raise NoteValidationError('逐字稿笔记必须附上所选原文块。')
                    snapshot = self._resolve_snapshot(source_task_id, result, request.anchor)
                elif request.anchor is not None:
                    snapshot = self._resolve_snapshot(source_task_id, result, request.anchor)
                request_version = (request.anchor.document_version if request.anchor
                                   else current_version)
                fingerprint = _fingerprint(source_task_id, request, request_version)
                media = result.media
                title = result.title or (media.title if media else '') or ''
                source_url = (media.source_url if media else '') or ''
                note_id = uuid4().hex
                now = _now()
                conn.execute(
                    "INSERT INTO notes (note_id, owner_scope, source_task_id, document_version,"
                    " source_title, source_url, source_kind, source_blocks_snapshot,"
                    " answer_excerpt, title, body, revision, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                    (note_id, scope, source_task_id, current_version, title, source_url,
                     request.source_kind, json.dumps(snapshot, ensure_ascii=False),
                     request.answer_excerpt, request.title, request.body, now, now),
                )
                conn.execute(
                    "INSERT INTO note_create_operations (owner_scope, idempotency_key, fingerprint, note_id)"
                    " VALUES (?, ?, ?, ?)",
                    (scope, request.idempotency_key, fingerprint, note_id),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM notes WHERE note_id = ?", (note_id,)).fetchone()
                return (self._row_to_note(conn, row), True)
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _resolve_snapshot(source_task_id: str, result: AnalysisResult, anchor) -> list[dict]:
        document = build_document(source_task_id, result)
        try:
            blocks = resolve_anchor(document, anchor, max_blocks=32, max_chars=2000)
        except DocumentVersionConflict as exc:
            raise NoteConflict(str(exc)) from exc
        except ValueError as exc:
            raise NoteValidationError(str(exc)) from exc
        return [block.model_dump() for block in blocks]

    def _row_to_note(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Note:
        task = conn.execute("SELECT result_json FROM tasks WHERE task_id = ?",
                            (row['source_task_id'],)).fetchone()
        if task is None:
            state = 'unavailable'
        else:
            try:
                current = document_version(AnalysisResult.model_validate_json(task['result_json']))
                state = 'available' if current == row['document_version'] else 'changed'
            except Exception:  # noqa: BLE001 - 旧库/损坏文稿按已变化处理，不拖垮整个列表
                state = 'changed'
        return Note(
            note_id=row['note_id'], source_task_id=row['source_task_id'],
            document_version=row['document_version'], source_title=row['source_title'],
            source_url=row['source_url'], source_kind=row['source_kind'],
            source_blocks_snapshot=json.loads(row['source_blocks_snapshot']),
            answer_excerpt=row['answer_excerpt'], title=row['title'], body=row['body'],
            revision=row['revision'], created_at=row['created_at'], updated_at=row['updated_at'],
            source_state=state,
        )

    def list(self, owner: str | None, *, task_id: str | None = None, q: str = '',
             cursor: str | None = None, limit: int = 20) -> NotePage:
        if not 1 <= limit <= 100:
            raise NoteValidationError('limit 必须在 1–100 之间。')
        clauses = ['owner_scope = ?']
        params: list = [_scope(owner)]
        after = None
        if cursor:
            after = self._decode_cursor(cursor, task_id, q)
            clauses.append('(updated_at < ? OR (updated_at = ? AND note_id < ?))')
            params += [after['updated_at'], after['updated_at'], after['note_id']]
        if task_id:
            clauses.append('source_task_id = ?')
            params.append(task_id)
        if q:
            escaped = q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            pattern = f'%{escaped}%'
            clauses.append("(title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' OR answer_excerpt LIKE ? ESCAPE '\\')")
            params += [pattern, pattern, pattern]
        sql = ('SELECT * FROM notes WHERE ' + ' AND '.join(clauses)
               + ' ORDER BY updated_at DESC, note_id DESC LIMIT ?')
        with self._connect() as conn:
            rows = conn.execute(sql, params + [limit + 1]).fetchall()
            items = [self._row_to_note(conn, row) for row in rows[:limit]]
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = self._encode_cursor(last['updated_at'], last['note_id'], task_id, q)
            return NotePage(items=items, next_cursor=next_cursor)

    @staticmethod
    def _encode_cursor(updated_at: str, note_id: str, task_id: str | None, q: str) -> str:
        payload = json.dumps({'updated_at': updated_at, 'note_id': note_id,
                              'task_id': task_id or None, 'q': q})
        return base64.urlsafe_b64encode(payload.encode()).decode()

    @staticmethod
    def _decode_cursor(cursor: str, task_id: str | None, q: str) -> dict:
        try:
            payload = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        except Exception as exc:  # noqa: BLE001
            raise NoteValidationError('分页游标无效。') from exc
        if not isinstance(payload, dict):
            raise NoteValidationError('分页游标无效。')
        if (payload.get('task_id') or None) != (task_id or None) or payload.get('q') != q:
            raise NoteValidationError('分页游标与筛选条件不匹配。')
        if not isinstance(payload.get('updated_at'), str) or not isinstance(payload.get('note_id'), str):
            raise NoteValidationError('分页游标无效。')
        return payload

    def get(self, note_id: str, owner: str | None) -> Note:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM notes WHERE note_id = ? AND owner_scope = ?",
                               (note_id, _scope(owner))).fetchone()
            if row is None:
                raise NoteNotFound('笔记不存在。')
            return self._row_to_note(conn, row)

    def update(self, note_id: str, owner: str | None, revision: int, title: str, body: str) -> Note:
        scope = _scope(owner)
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE notes SET title = ?, body = ?, revision = revision + 1, updated_at = ?"
                " WHERE note_id = ? AND owner_scope = ? AND revision = ?",
                (title, body, _now(), note_id, scope, revision),
            )
            if cursor.rowcount == 0:
                row = conn.execute("SELECT revision FROM notes WHERE note_id = ? AND owner_scope = ?",
                                   (note_id, scope)).fetchone()
                if row is None:
                    raise NoteNotFound('笔记不存在。')
                raise NoteConflict('笔记已在别处修改，请刷新后重试。')
            conn.commit()
            row = conn.execute("SELECT * FROM notes WHERE note_id = ?", (note_id,)).fetchone()
            return self._row_to_note(conn, row)

    def delete(self, note_id: str, owner: str | None, revision: int) -> None:
        scope = _scope(owner)
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM notes WHERE note_id = ? AND owner_scope = ? AND revision = ?",
                                  (note_id, scope, revision))
            if cursor.rowcount == 0:
                row = conn.execute("SELECT revision FROM notes WHERE note_id = ? AND owner_scope = ?",
                                   (note_id, scope)).fetchone()
                if row is None:
                    raise NoteNotFound('笔记不存在。')
                raise NoteConflict('笔记已在别处修改，请刷新后重试。')
            conn.commit()
