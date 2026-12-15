from __future__ import annotations

import json
import re
import time
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, ValidationError

from app import comments_api, study_cards
from app.errors import VideoInsightError, WorkflowError
from app.llm_settings import analyzer_for
from app.media_urls import media_platform
from app.schemas import CommentItem, TaskRecord, TaskStatus
from app.study import (
    _spread, bilingual_cues, chapter_guide, make_chapters, make_comment_report, sample_comments, study_document,
    translate_page, translation_pages, translation_progress, unique_text_comments,
)
from app.study_digest import has_chinese_density, plan_segment_batches
from app.study_media import bilingual_markdown, capture_frame, obsidian_archive
from app.subtitles import render_subtitles
from app.transcript_search import search_transcripts

_LOCKS = [Lock() for _ in range(64)]
_MAX_FRAMES = 24
_FRAME_REF = re.compile(r"(?:t-)?[0-9]{1,10}")
Language = Literal["zh", "en"]


class TranslationInput(BaseModel):
    language: Language = "en"
    page: int = Field(default=1, ge=1)


class CardsInput(BaseModel):
    source: Literal["keyword", "translation", "ai"]
    keyword: str = Field(default="", max_length=80)
    language: Language = "en"


class ReviewInput(BaseModel):
    grade: study_cards.Grade


class FrameInput(BaseModel):
    block_id: int | None = Field(default=None, ge=1)
    seconds: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    note: str | None = Field(default=None, max_length=1200)


class FrameNoteInput(BaseModel):
    note: str = Field(max_length=1200)


class AutoFramesInput(BaseModel):
    allow_download: bool = False
    max_frames: int = Field(default=6, ge=1, le=8)


class RefreshInput(BaseModel):
    refresh: bool = False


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


def _generate(store, task, version, feature, build, *, refresh=False):
    with _lock(task.task_id, feature):
        cached = _read_json(store.read_study(task.task_id, version, feature), None)
        if cached is not None and not refresh:
            return cached
        try:
            data = build()
        except VideoInsightError as exc:
            raise HTTPException(422, str(exc)) from None
        _write(store, task, version, feature, json.dumps(data, ensure_ascii=False).encode())
        return data


def _mock(task, config):
    return config.mock_mode if task.request.use_mock is None else task.request.use_mock


def _completion(task, config):
    return None if _mock(task, config) else analyzer_for(config, task.request.client_id).complete_study


def _saved_translations(store, task, document, language):
    translated = {}
    for raw in store.read_study_features(task.task_id, document.version, f"translate:{language}:").values():
        rows = _read_json(raw, {})
        if isinstance(rows, dict):
            translated.update({int(key): value for key, value in rows.items()
                               if key.isascii() and key.isdecimal() and isinstance(value, str) and value.strip()})
    return translated


def _comment_sample(task, config) -> tuple[list[dict], str]:
    assert task.result is not None
    saved = task.result.comments or []
    job_id = task.result.diagnostics.get("comment_job_id")
    if isinstance(job_id, str) and config.comment_crawler_url:
        path = f"/jobs/{comments_api.checked_id(job_id)}/comments"
        rows = []
        for sort in ("likes", "newest"):
            try:
                data = comments_api.service_request(
                    "GET", path, config=config,
                    params={"owner": task.request.client_id or "", "sort": sort, "scope": "all", "limit": 32},
                )
            except HTTPException:
                if rows or saved:
                    break
                raise
            for raw in data.get("items", []):
                try:
                    rows.append(CommentItem.model_validate(raw))
                except ValidationError:
                    continue
            if type(data.get("total")) is int and data["total"] <= len(rows):
                break
        if rows:
            return sample_comments(rows), "来自当前采集任务，按热度和发布时间取样，兼顾已取得的回复。"
    return sample_comments(saved), "来自分析时保存的评论，取样兼顾热度、时间和回复。"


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


def _attachment(data, media_type, filename):
    return Response(data, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
    })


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
        notes = store.read_study_features(task.task_id, document.version, "frame-note:")
        rows = []
        for key in store.list_study_features(task.task_id, document.version, "frame:"):
            ref = key.removeprefix("frame:")
            if ref.isascii() and ref.isdigit() and (block := available.get(int(ref))):
                frame = asdict(block)
            elif re.fullmatch(r"t-[0-9]{1,10}", ref):
                start = int(ref[2:]) / 1000
                nearby = max((cue for cue in available.values() if cue.start <= start < cue.end),
                             key=lambda cue: (cue.start, -cue.id), default=None)
                frame = {**(asdict(nearby) if nearby else {"paragraph": None, "end": None, "text": ""}),
                         "id": ref, "start": start}
            else:
                continue
            rows.append({**frame, "note": notes.get(f"frame-note:{ref}", b"").decode(),
                         "url": f"/tasks/{task.task_id}/study/frames/{ref}"})
        return sorted(rows, key=lambda row: (row["start"], str(row["id"])))

    def should_fetch_video(task):
        return (not _mock(task, get_settings())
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

    def chapters_for(task, document, chapters):
        kind = ("sample" if _mock(task, get_settings()) else "ai") if chapters else "source"
        return {"chapters": chapters, "chapter_guide": chapter_guide(document, chapters), "chapter_kind": kind}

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
        chapters = _read_json(store.read_study(task.task_id, document.version, "chapters"), [])
        return {
            "version": document.version,
            "can_capture": video_url is not None,
            "video_ready": video is not None,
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
            "mock": _mock(task, get_settings()),
            **chapters_for(task, document, chapters),
            "frames": frames_for(store, task, document),
            "frame_limit": _MAX_FRAMES,
            "comment_report": _read_json(store.read_study(task.task_id, document.version, "comment-report"), None),
        }

    @router.get("/tasks/{task_id}/study")
    def get_study(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        return describe(get_store(), task, document)

    @router.post("/tasks/{task_id}/study/chapters")
    def generate_chapters(task_id: str, body: RefreshInput | None = None,
                          x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        chapters = _generate(get_store(), task, document.version, "chapters",
                             lambda: make_chapters(document, _completion(task, get_settings())),
                             refresh=bool(body and body.refresh))
        return chapters_for(task, document, chapters)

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
                previous_raw = store.read_study(task.task_id, document.version, key)
                translated = _read_json(previous_raw, {})
                pending = [row for row in batch if not translated.get(str(row.id))]
                if pending:
                    # Digest sends short batches and keeps the valid rows in a partial response.
                    group = plan_segment_batches(pending, max_segments=9, max_chars=1200)[0]
                    try:
                        valid = translate_page(group, language, _completion(task, get_settings()))
                        if not valid:
                            raise WorkflowError("这批译文没有可对齐的原文片段，请重试。")
                    except VideoInsightError as exc:
                        if not translated:
                            raise HTTPException(422, str(exc)) from None
                        warning = str(exc)
                    else:
                        new_rows = {str(row_id): text for row_id, text in valid.items()}
                        merged = {**translated, **new_rows}
                        payload = json.dumps(merged, ensure_ascii=False).encode()
                        if not store.update_study(task, document.version, save={key: payload},
                                                  expected=(key, previous_raw)):
                            latest_raw = store.read_study(task.task_id, document.version, key)
                            latest = _read_json(latest_raw, {})
                            latest.update(new_rows)
                            if not store.update_study(task, document.version,
                                                      save={key: json.dumps(latest, ensure_ascii=False).encode()},
                                                      expected=(key, latest_raw)):
                                raise HTTPException(404, "任务已不可用。")
                        if len(valid) < len(group):
                            warning = "部分片段未对齐。已保存译文，可继续翻译剩余片段。"
        saved = _saved_translations(store, task, document, language)
        progress = translation_progress(pages, saved)
        download_ready = next(bilingual_cues(document, saved), None) is not None if progress["timed"] else bool(saved)
        return {"language": language, "page": page, "pages": len(pages), "progress": progress,
                "download_ready": download_ready,
                "warning": warning, "remaining": sum(row.id not in saved for row in batch),
                "rows": [{**asdict(block), "translation": saved.get(block.id)} for block in batch]}

    @router.get("/tasks/{task_id}/study/translation")
    def get_translation(task_id: str, language: Language = "en", page: int = Query(1, ge=1),
                        x_client_id: str | None = Header(default=None)):
        return translation(task_id, client_id(x_client_id), language, page, generate=False)

    @router.post("/tasks/{task_id}/study/translation")
    def generate_translation(task_id: str, body: TranslationInput, x_client_id: str | None = Header(default=None)):
        return translation(task_id, client_id(x_client_id), body.language, body.page, generate=True)

    @router.get("/tasks/{task_id}/study/translation/download")
    def download_translation(task_id: str, language: Language = "en",
                             x_client_id: str | None = Header(default=None),
                             client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        task, document = load(task_id, media_client_id(x_client_id, client_cookie))
        translated = _saved_translations(get_store(), task, document, language)
        if any(block.start is not None for block in document.blocks):
            cues = list(bilingual_cues(document, translated))
            if not cues:
                raise HTTPException(409, "还没有完整的双语字幕，可以继续翻译后下载。")
            return _attachment(render_subtitles(cues, "srt"), "application/x-subrip", f"{task_id}-{language}.srt")
        if not translated:
            raise HTTPException(409, "还没有已保存的译文。")
        return _attachment(bilingual_markdown(document, translated, language), "text/markdown",
                           f"{task_id}-{language}.md")

    def read_cards(task, document):
        raw = get_store().read_study(task.task_id, document.version, "cards")
        return raw, json.loads(raw) if raw else []

    def save_cards(task, document, previous, cards):
        content = json.dumps(cards, ensure_ascii=False).encode()
        if not get_store().update_study(task, document.version, save={"cards": content},
                                        expected=("cards", previous)):
            raise HTTPException(409, "原文或卡片已变动，请刷新卡片后再试。")

    @router.get("/tasks/{task_id}/study/cards")
    def get_cards(task_id: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        return study_cards.describe(read_cards(task, document)[1], document)

    @router.post("/tasks/{task_id}/study/cards")
    def add_cards(task_id: str, body: CardsInput, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        raw, cards = read_cards(task, document)
        if len(cards) >= study_cards.LIMIT:
            raise HTTPException(409, "卡片已满，请先移除不再需要的卡片。")
        try:
            if body.source == "keyword":
                candidates = study_cards.keyword_cards(document, body.keyword)
                empty = "没有包含这个词的完整例句，请换个关键词。"
            elif body.source == "translation":
                saved = _saved_translations(get_store(), task, document, body.language)
                candidates = ((b.id, b.text, saved[b.id]) for b in document.blocks if b.id in saved)
                empty = "还没有这个语种的译文，请先在双语字幕中翻译。"
            else:
                candidates = study_cards.ai_cards(document, _completion(task, get_settings()))
                empty = "没有找到能与原文核对的问答，请重试或使用关键词挖空。"
            added, skipped, full = study_cards.merge(cards, candidates, body.source)
        except VideoInsightError as exc:
            raise HTTPException(422, str(exc)) from None
        if not added and not skipped:
            raise HTTPException(422, empty)
        if added:
            save_cards(task, document, raw, cards)
        return {**study_cards.describe(cards, document), "added": added, "skipped": skipped, "full": full}

    @router.get("/tasks/{task_id}/study/cards/download")
    def download_cards(task_id: str, x_client_id: str | None = Header(default=None),
                       client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        task, document = load(task_id, media_client_id(x_client_id, client_cookie))
        _, cards = read_cards(task, document)
        if not cards:
            raise HTTPException(409, "还没有可导出的卡片。")
        package = study_cards.anki_package(task_id, task.result.media.title or "", cards, document)
        return _attachment(package, "application/octet-stream", f"{task_id}.apkg")

    def change_card(task_id, owner, card_id, grade):
        task, document = load(task_id, owner)
        raw, cards = read_cards(task, document)
        for index, card in enumerate(cards):
            if card["id"] != card_id:
                continue
            if grade is None:
                cards.pop(index)
            else:
                now = study_cards.now_seconds()
                if card["next_review"] > now:
                    raise HTTPException(409, "这张卡已复习，请刷新卡片。")
                cards[index] = study_cards.schedule(card, grade, now)
            save_cards(task, document, raw, cards)
            if grade is not None:
                return {"review": {key: cards[index][key] for key in ("id", "days", "next_review")}}
            return study_cards.describe(cards, document)
        raise HTTPException(404, "卡片不存在，请刷新卡片。")

    @router.post("/tasks/{task_id}/study/cards/{card_id}")
    def review_card(task_id: str, card_id: str, body: ReviewInput, x_client_id: str | None = Header(default=None)):
        return change_card(task_id, client_id(x_client_id), card_id, body.grade)

    @router.delete("/tasks/{task_id}/study/cards/{card_id}")
    def delete_card(task_id: str, card_id: str, x_client_id: str | None = Header(default=None)):
        return change_card(task_id, client_id(x_client_id), card_id, None)

    def ensure_video(task, *, allow_download: bool):
        path = video_for(task)
        if path is not None:
            return path
        if not should_fetch_video(task):
            raise HTTPException(409, "当前任务没有可截取的视频画面。")
        if not allow_download:
            raise HTTPException(409, "视频尚未缓存到服务器，请点击“下载视频并提取关键帧”后截取。")
        with _lock(task.task_id, "video-fetch"):
            path = video_for(task)
            if path is None:
                try:
                    fetch_source_video(task)
                except VideoInsightError as exc:
                    raise HTTPException(422, str(exc)) from None
                path = video_for(task)
        if path is None:
            raise HTTPException(409, "当前任务没有可截取的视频画面。")
        return path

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
        notes = {f"frame-note:{ref}": body.note.strip().encode()} if body.note is not None else {}
        if store.read_study(task_id, document.version, key) is None:
            path = ensure_video(task, allow_download=True)
            try:
                image = capture_frame(path, seconds)
            except VideoInsightError as exc:
                raise HTTPException(422, str(exc)) from None
            with _lock(task_id, "frames"):
                if store.read_study(task_id, document.version, key) is None:
                    if len(store.list_study_features(task_id, document.version, "frame:")) >= _MAX_FRAMES:
                        raise HTTPException(409, f"每份学习资料最多保存 {_MAX_FRAMES} 张截图。")
                    if not store.update_study(task, document.version, save={key: image, **notes}):
                        raise HTTPException(404, "任务已不可用。")
        return {"frames": frames_for(store, task, document)}

    def auto_frame_targets(task, document, chapters: list[dict], max_frames: int) -> list[tuple[float, str]]:
        duration = float(task.result.media.duration or 0)
        if duration <= 0:
            duration = float(max((b.end for b in document.blocks if b.end is not None), default=0) or 0)
        guide = chapter_guide(document, chapters)
        timed = [row for row in guide if row["start"] is not None]
        has_ai = bool(chapters)
        raw_targets: list[tuple[float, str]] = []
        if len(timed) >= 2 or (timed and duration < 5):
            for row in _spread(timed, max_frames):
                sec = float(row["start"])
                if sec < 0.8:
                    upper = float(row["range_end"]) if row.get("range_end") else duration
                    if upper > 2.5:
                        sec = min(2.0, upper * 0.25)
                if duration > 0.2 and sec >= duration:
                    sec = max(0.0, duration - 0.5)
                note = row["title"] if has_ai and row.get("title") else ""
                raw_targets.append((sec, note))
        elif duration > 0:
            if duration < 3:
                raw_targets.append((duration / 2.0, ""))
            else:
                count = min(max_frames, 5 if duration >= 20 else 3)
                for index in range(count):
                    ratio = 0.12 + index * (0.72 / max(1, count - 1))
                    raw_targets.append((duration * ratio, ""))
        normalized: list[tuple[float, str]] = []
        for sec, note in sorted(raw_targets, key=lambda item: item[0]):
            sec = round(max(0.0, sec) * 1000) / 1000
            if duration > 0 and sec >= duration:
                continue
            if normalized and sec - normalized[-1][0] < 1.5:
                continue
            normalized.append((sec, note))
        return normalized[:max_frames]

    @router.post("/tasks/{task_id}/study/frames/auto")
    def auto_frames(task_id: str, body: AutoFramesInput | None = None,
                    x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        store = get_store()
        allow_download = bool(body and body.allow_download)
        max_frames = body.max_frames if body else 6
        path = ensure_video(task, allow_download=allow_download)
        chapters = _read_json(store.read_study(task_id, document.version, "chapters"), [])
        targets = auto_frame_targets(task, document, chapters, max_frames)
        if not targets:
            raise HTTPException(422, "未能确定可自动提取的时间点，请手动输入时间截帧。")
        existing_rows = frames_for(store, task, document)
        existing_ms = [round(row["start"] * 1000) for row in existing_rows]
        slots = max(0, _MAX_FRAMES - len(existing_rows))
        skipped = 0
        pending: list[tuple[int, float, str]] = []
        for sec, note in targets:
            ms = round(sec * 1000)
            if any(abs(ms - saved_ms) < 1000 for saved_ms in existing_ms):
                skipped += 1
                continue
            if len(pending) >= slots:
                skipped += 1
                continue
            pending.append((ms, sec, note))
        captured: list[tuple[int, bytes, bytes | None]] = []
        failed = 0
        deadline = time.monotonic() + 45.0
        for ms, sec, note in pending:
            if captured and time.monotonic() >= deadline:
                break
            try:
                note_bytes = note.strip().encode() if note.strip() else None
                captured.append((ms, capture_frame(path, sec), note_bytes))
            except VideoInsightError:
                failed += 1
        added = 0
        if captured:
            with _lock(task_id, "frames"):
                ok, added, tx_skipped = store.insert_study_frames(
                    task, document.version, captured, limit=_MAX_FRAMES,
                )
                skipped += tx_skipped
                if not ok:
                    raise HTTPException(404, "任务已不可用。")
        final_frames = frames_for(store, task, document)
        if added == 0 and failed > 0 and not final_frames:
            raise HTTPException(422, "无法自动提取有效视频画面，请尝试手动选择其他时间截图。")
        return {"frames": final_frames, "video_ready": True, "added": added, "skipped": skipped, "failed": failed}

    @router.patch("/tasks/{task_id}/study/frames/{ref}")
    def edit_frame_note(task_id: str, ref: str, body: FrameNoteInput, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        store = get_store()
        with _lock(task_id, "frames"):
            if not _FRAME_REF.fullmatch(ref) or not store.update_study(
                task, document.version, save={f"frame-note:{ref}": body.note.strip().encode()}, require=f"frame:{ref}",
            ):
                raise HTTPException(404, "截图不存在。")
            return {"frames": frames_for(store, task, document)}

    @router.delete("/tasks/{task_id}/study/frames/{ref}")
    def delete_frame(task_id: str, ref: str, x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        store = get_store()
        with _lock(task_id, "frames"):
            if not _FRAME_REF.fullmatch(ref) or not store.update_study(
                task, document.version, remove=(f"frame:{ref}", f"frame-note:{ref}"), require=f"frame:{ref}",
            ):
                raise HTTPException(404, "截图不存在。")
            return {"frames": frames_for(store, task, document)}

    @router.get("/tasks/{task_id}/study/frames/{ref}")
    def frame_image(task_id: str, ref: str, x_client_id: str | None = Header(default=None),
                    client_cookie: str | None = Cookie(default=None, alias=client_cookie_name)):
        _, document = load(task_id, media_client_id(x_client_id, client_cookie))
        if not _FRAME_REF.fullmatch(ref):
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
        translations = {lang: _saved_translations(store, task, document, lang) for lang in ("en", "zh")}
        report = _read_json(store.read_study(task.task_id, document.version, "comment-report"), None)
        content = obsidian_archive(task, document, chapter_guide(document, chapters), frames, translations, report)
        return _attachment(content, "application/zip", f"videoinsight-{task_id}.zip")

    @router.get("/tasks/{task_id}/study/comment-source")
    def comment_source(task_id: str, x_client_id: str | None = Header(default=None)):
        task, _ = load(task_id, client_id(x_client_id))
        return _comment_source(task, get_settings())

    @router.post("/tasks/{task_id}/study/comment-report")
    def generate_comment_report(task_id: str, body: RefreshInput | None = None,
                                x_client_id: str | None = Header(default=None)):
        task, document = load(task_id, client_id(x_client_id))
        config = get_settings()

        def build():
            sources, scope = _comment_sample(task, config)
            if not sources:
                state = _comment_source(task, config)
                raise WorkflowError(state["message"] or "请先在观众评论中取得评论，再生成观点对照。")
            return make_comment_report(sources, scope, document, _completion(task, config))

        report = _generate(get_store(), task, document.version, "comment-report", build,
                           refresh=bool(body and body.refresh))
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
