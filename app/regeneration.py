"""Owned, idempotent generation from an immutable transcript snapshot."""
from __future__ import annotations

from datetime import datetime
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.config import Settings
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo, TaskRecord, TaskStatus

PREFIX = 'regenerate://'
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class RegenerateRequest(BaseModel):
    mode: Literal[AnalysisMode.summary, AnalysisMode.interview] = AnalysisMode.summary
    idempotency_key: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=128)
    llm_provider: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_protocol: str | None = None
    llm_api_key: str | None = Field(default=None, exclude=True, repr=False)


class RegenerationStore:
    def __init__(self, settings: Settings):
        self.path = settings.db_path
        with _LOCKS_GUARD:
            self.lock = _LOCKS.setdefault(str(self.path.resolve()), threading.RLock())
        with self.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS regenerations (
                task_id TEXT PRIMARY KEY, source_task_id TEXT NOT NULL,
                owner TEXT NOT NULL, idem TEXT NOT NULL, fingerprint TEXT NOT NULL,
                snapshot TEXT NOT NULL, needs_credentials INTEGER NOT NULL,
                UNIQUE(owner, source_task_id, idem))''')
            conn.execute('''CREATE TRIGGER IF NOT EXISTS remove_regeneration_snapshot
                AFTER DELETE ON tasks BEGIN DELETE FROM regenerations WHERE task_id=OLD.task_id; END''')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create(self, source_id: str, owner: str | None, options: RegenerateRequest):
        # Caller holds lock through queue admission. SQLite also serializes source
        # deletion, snapshotting and task creation in one write transaction.
        values = options.model_dump(mode='json', exclude={'idempotency_key'})
        values['credential_digest'] = hashlib.sha256((options.llm_api_key or '').encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (source_id,)).fetchone()
            if row is None or row['client_id'] != owner:
                raise HTTPException(404, 'Task not found')
            source_request = AnalyzeRequest.model_validate_json(row['request_json'])
            # Keep retries and execution settings for sources originally owned by a browser.
            scope = json.dumps(source_request.client_id)
            prior = conn.execute('''SELECT r.*, t.client_id AS task_owner FROM regenerations r JOIN tasks t USING(task_id)
                WHERE r.owner=? AND r.source_task_id=? AND r.idem=?''',
                (scope, source_id, options.idempotency_key)).fetchone()
            if prior:
                if prior['task_owner'] != owner:
                    browser_id = source_request.client_id
                    if not browser_id or browser_id.startswith('account:') or prior['task_owner'] != browser_id:
                        raise HTTPException(404, 'Task not found')
                    # The source may have been adopted by a link retry before its
                    # legacy children. Move only this child inside the transaction.
                    conn.execute('UPDATE tasks SET client_id=? WHERE task_id=?', (owner, prior['task_id']))
                if prior['fingerprint'] != fingerprint:
                    raise HTTPException(409, '同一请求标识不能用于不同的生成配置。')
                return prior['task_id'], None
            result = AnalysisResult.model_validate_json(row['result_json']) if row['result_json'] else None
            complete = result and (row['status'] == 'succeeded' or result.diagnostics.get('transcript_complete') is True)
            if row['status'] not in ('succeeded', 'failed') or not complete or not result.transcript.strip():
                raise HTTPException(422, '该任务尚无完整逐字稿，不能重新生成。')
            result.mode = options.mode
            result.output = ''
            result.title = ''
            result.artifacts = {}
            result.media = result.media.model_copy(update={'audio_path': None, 'image_paths': []})
            # Preserve public provenance and the existing comment job reference.
            result.diagnostics = {
                k: v for k, v in result.diagnostics.items()
                if k.startswith('asr_') or k in ('comment_job_id', 'comments_source',
                    'audio_used_for_transcript', 'audio_asr_provider', 'audio_asr_model',
                    'audio_asr_status', 'ocr_seconds')
            }
            result.diagnostics.update(transcript_complete=True, source_task_id=source_id,
                source_transcript_sha256=hashlib.sha256(result.transcript.encode()).hexdigest(),
                comments_snapshot_at=row['updated_at'] if result.comments else None,
                skipped_stages=['download', 'transcode', 'asr'], regeneration=True)
            request = AnalyzeRequest(url=PREFIX + source_id, mode=options.mode, use_mock=source_request.use_mock,
                client_id=source_request.client_id, with_comments=False,
                **{k: getattr(options, k) for k in ('llm_provider','llm_base_url','llm_model','llm_protocol','llm_api_key')})
            task_id = uuid4().hex
            now = datetime.now().isoformat(timespec='seconds')
            conn.execute('''INSERT INTO tasks
                (task_id,status,request_json,result_json,error,created_at,updated_at,client_id)
                VALUES(?, 'queued', ?, NULL, NULL, ?, ?, ?)''',
                (task_id, request.model_dump_json(), now, now, owner))
            conn.execute('INSERT INTO regenerations VALUES(?,?,?,?,?,?,?)',
                (task_id, source_id, scope, options.idempotency_key, fingerprint,
                 result.model_dump_json(), int(bool(options.llm_api_key))))
        return task_id, request

    def load(self, task_id: str):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM regenerations WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('重生成快照已不存在，请重新提交。')
        return AnalysisResult.model_validate_json(row['snapshot']), bool(row['needs_credentials'])

    def discard(self, task_id: str, *, task=False):
        with self.connect() as conn:
            conn.execute('DELETE FROM regenerations WHERE task_id=?', (task_id,))
            if task: conn.execute('DELETE FROM tasks WHERE task_id=?', (task_id,))


def run_regeneration_task(task_id, request, store, runtime_settings):
    from time import perf_counter
    from app import workflow
    from app.task_control import TaskInterrupted, execution_registry, task_io_lock

    pinned = execution_registry.current_generation(task_id)
    current = store.get(task_id)
    if current is None or current.status == TaskStatus.paused:
        return
    gen = pinned if pinned is not None else current.run_generation
    if current.run_generation != gen:
        return
    if not store.set_running(task_id, generation=gen):
        return
    started = perf_counter()

    def guarded_update(partial):
        execution_registry.raise_if_stopped(task_id)
        if not store.set_partial_result(task_id, partial, generation=gen):
            raise TaskInterrupted("deleted" if store.get(task_id) is None else "paused")

    try:
        execution_registry.raise_if_stopped(task_id)
        result, needs_credentials = RegenerationStore(runtime_settings).load(task_id)
        guarded_update(result)
        if needs_credentials and not request.llm_api_key:
            raise ValueError('重启后临时模型凭据不可用，请重新填写凭据并提交。')
        use_mock = runtime_settings.mock_mode if request.use_mock is None else request.use_mock
        llm = workflow._select_llm(request, use_mock, runtime_settings)
        metadata = workflow._build_metadata(title=result.media.title, author=result.media.author,
            duration=result.media.duration, url=result.media.source_url,
            source_kind=result.media.source_kind, image_count=result.media.image_count,
            audio_used_for_transcript=bool((result.diagnostics or {}).get("audio_used_for_transcript")))
        workflow._generate_live_output(result, llm, result.transcript, metadata,
            guarded_update,
            workflow.render_comments_block(result.comments)
            if result.comments and result.media.source_kind != 'image_post' else None,
            task_id=task_id)
        execution_registry.raise_if_stopped(task_id)
        result.title = workflow.generate_result_title(result.output, result.mode, fallback=result.media.title)
        result.diagnostics.update(generation_seconds=round(perf_counter()-started, 4),
                                  total_seconds=round(perf_counter()-started, 4))
        with task_io_lock(task_id):
            if not execution_registry.is_stopped(task_id):
                store.set_succeeded(task_id, result, generation=gen)
    except TaskInterrupted as exc:
        if exc.reason == "paused":
            store.set_paused(task_id, "任务已暂停，点击继续即可恢复。", generation=gen)
    except Exception as exc:
        # Provider errors already redact secrets; unexpected exceptions stay private.
        from app.errors import VideoInsightError
        message = str(exc) if isinstance(exc, (VideoInsightError, ValueError)) else '重新生成失败，请重试。'
        if request.llm_api_key: message = message.replace(request.llm_api_key, '[REDACTED]')
        store.set_failed(task_id, message, generation=gen)
    finally:
        with task_io_lock(task_id):
            if store.get(task_id) is None:
                from app.cleanup import remove_task_artifacts
                remove_task_artifacts(runtime_settings, task_id)
