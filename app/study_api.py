from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, ValidationError

from app import comments_api
from app.errors import VideoInsightError, WorkflowError
from app.llm_settings import analyzer_for
from app.media_urls import media_platform
from app.schemas import CommentItem, TaskRecord, TaskStatus
from app.study import (
    make_chapters, make_comment_report, sample_comments, study_document, translate_page, translation_pages,
    unique_text_comments,
)
from app.study_digest import has_chinese_density, plan_segment_batches
from app.study_media import capture_frame, obsidian_archive
from app.transcript_search import search_transcripts

_LOCKS = [Lock() for _ in range(64)]
_MAX_FRAMES = 24
Language = Literal["zh", "en"]


class TranslationInput(BaseModel):
    language: Language = "en"
    page: int = Field(default=1, ge=1)


class FrameInput(BaseModel):
    block_id: int | None = Field(default=None, ge=1)
    seconds: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)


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


def _comment_source(task, config) -> dict:
    assert task.result is not None
    saved = len(unique_text_comments(task.result.comments or []))
    state = {"status": "available" if saved else "missing", "total": saved, "message": ""}
    job_id = task.result.diagnostics.get("comment_job_id")
    if not isinstance(job_id, str) or not config.comment_crawler_url:
        return state
    try:
        info = comments_api.service_request(
            "GET", f"/jobs/{comments_api.checked_id(job_id)}", config=config,
            params={"owner": task.request.client_id or ""},
        )
    except HTTPException as exc:
        if not saved:
            state.update(status="unavailable", message=str(exc.detail))
        return state
    total = info.get("total")
    state.update(status=info.get("status") or state["status"],
                 total=max(saved, total) if type(total) is int else saved,
                 message=info.get("message") or "")
    return state


def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def create_study_router(*, get_store, get_settings, owned_task, client_id, media_client_id,
                        resolve_media_path, fetch_source_video, is_video_extension, client_cookie_name: str) -> APIRouter:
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
            ref = key.removeprefix("frame:")
            if ref.isascii() and ref.isdigit() and (block := available.get(int(ref))):
                frame = asdict(block)
            elif re.fullmatch(r"t-[0-9]{1,10}", ref):
                start = int(ref[2:]) / 1000
                frame = {"id": ref, "paragraph": None, "start": start, "end": None, "text": ""}
            else:
                continue
            rows.append({**frame, "url": f"/tasks/{task.task_id}/study/frames/{ref}"})
        return sorted(rows, key=lambda row: (row["start"], str(row["id"])))

    def should_fetch_video(task):
        use_mock = task.request.use_mock
        return (not (get_settings().mock_mode if use_mock is None else use_mock)
                and task.result.media.source_kind not in {"image_post", "subtitle"}
                and media_platform(str(task.request.url)) is not None)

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
        video = video_for(task)
        video_url = None
        if video or should_fetch_video(task):
            stored = resolve_media_path(task)
            endpoint = "media" if stored and video and stored.resolve() == video else "video"
            video_url = f"/tasks/{task.task_id}/{endpoint}"
        source_language = str(task.result.diagnostics.get("subtitle_language") or "").lower().removeprefix("ai-")
        chinese_source = (source_language.startswith("zh") if source_language else
                          has_chinese_density(" ".join(block.text for block in document.blocks[:6])))
        return {
            "can_capture": video_url is not None,
            "video_url": video_url,
            "duration": task.result.media.duration,
            "can_chapter": bool(document.blocks),
            "has_timeline": any(block.start is not None for block in document.blocks),
            "target_language": "en" if chinese_source else "zh",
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
        warning = None
        if generate:
            with _lock(task.task_id, key):
                translated = _read_json(store.read_study(task.task_id, document.version, key), {})
                pending = [row for row in batch if not translated.get(str(row.id))]
                if pending:
                    # Digest sends short batches and keeps the valid rows in a partial response.
                    group = plan_segment_batches(pending, max_segments=4, max_chars=1200)[0]
                    try:
                        valid = translate_page(group, language, _completion(task, get_settings()))
                        if not valid:
                            raise WorkflowError("这批译文没有可对齐的原文片段，请重试。")
                    except VideoInsightError as exc:
                        if not translated:
                            raise HTTPException(422, str(exc)) from None
                        warning = str(exc)
                    else:
                        translated.update({str(row_id): text for row_id, text in valid.items()})
                        _write(store, task, document.version, key, json.dumps(translated, ensure_ascii=False).encode())
                        if len(valid) < len(group):
                            warning = "部分片段未对齐。已保存译文，可继续翻译剩余片段。"
        else:
            translated = _read_json(store.read_study(task_id, document.version, key), {})
        return {"language": language, "page": page, "pages": len(pages),
                "warning": warning, "remaining": sum(not translated.get(str(row.id)) for row in batch),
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
        if (body.block_id is None) == (body.seconds is None):
            raise HTTPException(422, "请选择一个原文片段或输入截图时间。")
        if body.block_id is not None:
            block = next((row for row in document.blocks if row.id == body.block_id and row.start is not None), None)
            if block is None:
                raise HTTPException(422, "请选择带时间戳的原文片段。")
            seconds, ref = block.start, str(block.id)
        else:
            millis = round(body.seconds * 1000)
            seconds, ref = millis / 1000, f"t-{millis}"
        duration = task.result.media.duration
        if duration and seconds >= duration:
            raise HTTPException(422, "截图时间超出了视频时长。")
        key = f"frame:{ref}"
        with _lock(task_id, "frames"):
            if store.read_study(task_id, document.version, key) is None:
                if len(store.list_study_features(task_id, document.version, "frame:")) >= _MAX_FRAMES:
                    raise HTTPException(409, f"每份学习资料最多保存 {_MAX_FRAMES} 张截图。")
                path = video_for(task)
                try:
                    # BiliNote fetches the source on demand before taking a screenshot.
                    if path is None and should_fetch_video(task):
                        fetch_source_video(task)
                        path = video_for(task)
                    if path is None:
                        raise HTTPException(409, "当前任务没有可截取的视频画面。")
                    image = capture_frame(path, seconds)
                except VideoInsightError as exc:
                    raise HTTPException(422, str(exc)) from None
                _write(store, task, document.version, key, image)
        return {"frames": frames_for(store, task, document)}

    @router.get("/tasks/{task_id}/study/frames/{ref}")
    def frame_image(task_id: str, ref: str, x_client_id: str | None = Header(default=None),
                    client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        _, document = load(task_id, media_client_id(x_client_id, client_cookie))
        if not re.fullmatch(r"(?:t-)?[0-9]{1,10}", ref):
            raise HTTPException(404, "截图不存在。")
        data = get_store().read_study(task_id, document.version, f"frame:{ref}")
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
                frames.append((row, image))
        return Response(obsidian_archive(task, chapters, frames), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="videoinsight-{task_id}.zip"',
            "Cache-Control": "private, no-store",
        })

    @router.get("/tasks/{task_id}/study/comment-source")
    def comment_source(task_id: str, x_client_id: str | None = Header(default=None)):
        task, _ = load(task_id, client_id(x_client_id))
        return _comment_source(task, get_settings())

    @router.post("/tasks/{task_id}/study/comment-report")
    def generate_comment_report(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        config = get_settings()

        def build():
            sources, scope = _comment_sample(task, config)
            if not sources:
                state = _comment_source(task, config)
                raise WorkflowError(state["message"] or "请先在观众评论中取得评论，再生成观点对照。")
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
