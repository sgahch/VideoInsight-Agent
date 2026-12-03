from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, ValidationError

from app import comments_api
from app.errors import VideoInsightError, WorkflowError
from app.llm_settings import analyzer_for
from app.schemas import CommentItem, TaskRecord, TaskStatus
from app.study import make_chapters, make_comment_report, sample_comments, study_document, translate_page, translation_pages
from app.study_media import capture_frame, obsidian_archive
from app.transcript_search import search_transcripts

_LOCKS = [Lock() for _ in range(64)]
_MAX_FRAMES = 24
Language = Literal["zh", "en"]


class TranslationInput(BaseModel):
    language: Language = "en"
    page: int = Field(default=1, ge=1)


class FrameInput(BaseModel):
    block_id: int = Field(ge=1)


def _lock(task_id: str, feature: str):
    return _LOCKS[hash((task_id, feature)) % len(_LOCKS)]


def _read_json(value: bytes | None, default):
    if value is not None:
        try:
            return json.loads(value)
        except ValueError:
            pass
    return default


def _write(store, task: TaskRecord, version: str, feature: str, data: bytes) -> None:
    if not store.save_study(task, version, feature, data):
        raise HTTPException(404, "任务已不可用。")


def _generate(store, task, version, feature, build):
    with _lock(task.task_id, feature):
        cached = _read_json(store.read_study(task.task_id, version, feature), None)
        if cached is not None:
            return cached
        try:
            data = build()
        except VideoInsightError as exc:
            raise HTTPException(422, str(exc)) from None
        _write(store, task, version, feature, json.dumps(data, ensure_ascii=False).encode())
        return data


def _completion(task, config):
    use_mock = config.mock_mode if task.request.use_mock is None else task.request.use_mock
    return None if use_mock else analyzer_for(config, task.request.client_id).complete_study


def _comment_sample(task, config) -> tuple[list[dict], str]:
    assert task.result is not None
    job_id = task.result.diagnostics.get("comment_job_id")
    if isinstance(job_id, str) and config.comment_crawler_url:
        data = comments_api.service_request(
            "GET", f"/jobs/{comments_api.checked_id(job_id)}/comments", config=config,
            params={"owner": task.request.client_id or "", "sort": "likes", "scope": "all", "limit": 18},
        )
        rows = []
        for raw in data.get("items", []):
            try:
                rows.append(CommentItem.model_validate(raw))
            except ValidationError:
                continue
        if rows:
            return sample_comments(rows), "当前评论任务中按点赞取样，包含已采集的一级评论和回复。"
    return sample_comments(task.result.comments or []), "分析任务已保存的评论样本，按点赞取样。"


def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def create_study_router(*, get_store, get_settings, owned_task, client_id, media_client_id,
                        resolve_media_path, is_video_extension, client_cookie_name: str) -> APIRouter:
    router = APIRouter(dependencies=[Depends(_private_response)])

    def load(task_id: str, owner: str | None):
        task = owned_task(task_id, owner)
        if not task:
            raise HTTPException(404, "任务不存在。")
        if task.status is not TaskStatus.succeeded or task.result is None:
            raise HTTPException(409, "请在分析完成后使用学习资料。")
        return task, study_document(task.result)

    def frames_for(store, task, document):
        available = {block.id: block for block in document.blocks if block.start is not None}
        rows = []
        for key in store.list_study_features(task.task_id, document.version, "frame:"):
            block = available.get(int(key.removeprefix("frame:")))
            if block:
                rows.append({**asdict(block), "url": f"/tasks/{task.task_id}/study/frames/{block.id}"})
        return sorted(rows, key=lambda row: (row["start"], row["id"]))

    def video_for(task):
        stored = resolve_media_path(task)
        options = [stored] if stored else []
        cfg = get_settings()
        options.extend(sorted((cfg.tmp_dir / task.task_id).glob("*.video.mp4")))
        roots = (cfg.media_dir.resolve() / task.task_id, cfg.tmp_dir.resolve() / task.task_id)
        for path in options:
            resolved = path.resolve()
            if (resolved.is_file() and is_video_extension(resolved)
                    and any(resolved.is_relative_to(root) for root in roots)):
                return resolved
        return None

    def describe(store, task, document):
        return {
            "can_capture": video_for(task) is not None,
            "can_chapter": any(block.start is not None for block in document.blocks),
            "has_text": bool(document.blocks),
            "anchors": [
                {"id": block.id, "paragraph": block.paragraph, "start": block.start, "end": block.end}
                for block in document.blocks
                if block.start is not None and (block.id == 1 or document.blocks[block.id - 2].paragraph != block.paragraph)
            ],
            "mock": (get_settings().mock_mode if task.request.use_mock is None else task.request.use_mock),
            "chapters": _read_json(store.read_study(task.task_id, document.version, "chapters"), []),
            "frames": frames_for(store, task, document),
            "comment_report": _read_json(store.read_study(task.task_id, document.version, "comment-report"), None),
        }

    @router.get("/tasks/{task_id}/study")
    def get_study(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        return describe(get_store(), task, document)

    @router.post("/tasks/{task_id}/study/chapters")
    def generate_chapters(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        chapters = _generate(get_store(), task, document.version, "chapters",
                             lambda: make_chapters(document, _completion(task, get_settings())))
        return {"chapters": chapters}

    def translation(task_id: str, owner: str | None, language: Language, page: int, *, generate: bool):
        task, document = load(task_id, owner)
        pages = translation_pages(document)
        if page > len(pages):
            raise HTTPException(422, "该页没有可翻译的文字。")
        store = get_store()
        key = f"translate:{language}:{page}"
        batch = pages[page - 1]
        if generate:
            translated = _generate(store, task, document.version, key, lambda: {
                str(block_id): text for block_id, text in translate_page(batch, language, _completion(task, get_settings())).items()
            })
        else:
            translated = _read_json(store.read_study(task_id, document.version, key), {})
        return {"language": language, "page": page, "pages": len(pages),
                "rows": [{**asdict(block), "translation": translated.get(str(block.id))} for block in batch]}

    @router.get("/tasks/{task_id}/study/translation")
    def get_translation(task_id: str, language: Language = "en", page: int = Query(1, ge=1),
                        x_client_id: str | None = Header(default=None)):
        return translation(task_id, client_id(x_client_id), language, page, generate=False)

    @router.post("/tasks/{task_id}/study/translation")
    def generate_translation(task_id: str, body: TranslationInput, x_client_id: str | None = Header(default=None)):
        return translation(task_id, client_id(x_client_id), body.language, body.page, generate=True)

    @router.post("/tasks/{task_id}/study/frames")
    def save_frame(task_id: str, body: FrameInput, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        store = get_store()
        block = next((row for row in document.blocks if row.id == body.block_id and row.start is not None), None)
        if block is None:
            raise HTTPException(422, "请选择带时间戳的原文片段。")
        key = f"frame:{block.id}"
        with _lock(task_id, "frames"):
            if store.read_study(task_id, document.version, key) is None:
                if len(store.list_study_features(task_id, document.version, "frame:")) >= _MAX_FRAMES:
                    raise HTTPException(409, f"每份学习资料最多保存 {_MAX_FRAMES} 张截图。")
                path = video_for(task)
                if not path:
                    raise HTTPException(409, "当前任务没有已保存的视频画面。")
                try:
                    image = capture_frame(path, block.start)
                except VideoInsightError as exc:
                    raise HTTPException(422, str(exc)) from None
                _write(store, task, document.version, key, image)
        return {"frames": frames_for(store, task, document)}

    @router.get("/tasks/{task_id}/study/frames/{block_id}")
    def frame_image(task_id: str, block_id: int, x_client_id: str | None = Header(default=None),
                    client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        _, document = load(task_id, media_client_id(x_client_id, client_cookie))
        data = get_store().read_study(task_id, document.version, f"frame:{block_id}")
        if not data:
            raise HTTPException(404, "截图不存在。")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    @router.get("/tasks/{task_id}/study/obsidian")
    def export_obsidian(task_id: str, x_client_id: str | None = Header(default=None),
                        client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        task, document = load(task_id, media_client_id(x_client_id, client_cookie))
        store = get_store()
        chapters = _read_json(store.read_study(task_id, document.version, "chapters"), [])
        frames = []
        for row in frames_for(store, task, document):
            image = store.read_study(task_id, document.version, f"frame:{row['id']}")
            if image:
                frames.append((document.blocks[row["id"] - 1], image))
        return Response(obsidian_archive(task, chapters, frames), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="videoinsight-{task_id}.zip"',
            "Cache-Control": "private, no-store",
        })

    @router.post("/tasks/{task_id}/study/comment-report")
    def generate_comment_report(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        config = get_settings()

        def build():
            sources, scope = _comment_sample(task, config)
            if not sources:
                raise WorkflowError("请先在评论中心取得评论，再生成观点对照。")
            return make_comment_report(sources, scope, document, _completion(task, config))

        report = _generate(get_store(), task, document.version, "comment-report", build)
        return {"comment_report": report}

    @router.get("/library/transcript-search")
    def library_search(q: str = Query(min_length=1, max_length=160),
                       offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50),
                       x_client_id: str | None = Header(default=None)):
        query = q.strip()
        if not query:
            raise HTTPException(422, "请输入要查找的原文。")
        return search_transcripts(get_store().db_path, client_id(x_client_id), query, offset, limit)

    return router
