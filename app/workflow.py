from __future__ import annotations

import json
import logging
import traceback
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import replace
from collections.abc import Callable
from pathlib import Path
from threading import Thread
from time import perf_counter

from app.adapters.asr import format_transcript, select_transcriber
from app.adapters.comment_fetcher import fetch_comments_for_url
from app.comments_api import start_for_analysis
from app.adapters.downloader import YtDlpDownloader, select_downloader
from app.adapters.bilibili import is_bilibili_video_url
from app.adapters.llm import MockLlmAnalyzer, OpenAICompatibleAnalyzer
from app.config import Settings, settings
from app.errors import VideoInsightError
from app.media_urls import media_platform
from app.prompts import render_comments_block
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, CommentItem, MediaInfo, TranscriptSegment
from app.progress import ProgressReporter, drop_tracker, invalidate_calibration
from app.source_reuse import cache_canonical_url, resolve_reuse
from app.subtitles import is_subtitle_file, read_subtitles
from app.task_control import TaskInterrupted, execution_registry, task_io_lock
from app.task_store import SQLiteTaskStore

LOGGER = logging.getLogger(__name__)

# 提示词是否允许按时间戳组织大纲；workflow 当前传纯文本，保持 False（改 True 需同时传带时间戳的转写）
_INCLUDE_TIMESTAMPS_IN_PROMPT = False


def detect_platform(url: str) -> str:
    if url.strip().lower().startswith("upload://"):
        return "上传文件"
    return {
        "douyin": "抖音", "kuaishou": "快手", "bilibili": "B站",
        "xiaohongshu": "小红书", "youtube": "YouTube",
    }.get(media_platform(url), "未知平台")


def format_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "未知"
    total = int(seconds)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _build_metadata(
    *,
    title: str | None,
    author: str | None,
    duration: float | None,
    url: str,
    source_kind: str = 'video',
    image_count: int = 0,
    audio_used_for_transcript: bool = False,
) -> dict[str, str]:
    metadata = {
        "video_title": title or "未知标题",
        "author": author or "未知作者",
        "platform": detect_platform(url),
        "duration": format_duration(duration),
    }
    if source_kind == 'image_post':
        metadata['source_kind'] = source_kind
        metadata['duration'] = f'图文作品，共 {image_count} 张图片'
        metadata['content_scope'] = (
            '图片文字按原图编号排列，并已提取配乐/语音逐字稿；请综合图片正文、作品说明与配乐/语音内容总结，注意区分旁白语音与纯背景歌词。'
            if audio_used_for_transcript else '仅识别图片正文与作品说明，配乐没有作为文字依据。'
        )
    elif source_kind in {'subtitle', 'bilibili_subtitle'}:
        metadata['source_kind'] = source_kind
        metadata['content_scope'] = '只依据该作品的字幕正文回答。'
    return metadata


def _discard_transcode_intermediate(audio_path: Path | None, task_id: str) -> None:
    """转写完成后删掉 16kHz 中间 WAV。

    它是 ASR 的内部输入（`ParaformerTranscriber` 生成），转写完就没有任何代码
    再读它 —— `media.audio_path` 指向的是下载/上传的原始文件。一小时音频的
    16kHz 单声道 WAV 约 115 MB，按任务长期留着纯属浪费。删除失败只记日志。
    """
    if audio_path is None:
        return
    for leftover in audio_path.parent.glob(f"{task_id}-*.wav"):
        # 与 downloader/asr 的 _best_effort_unlink 同一约定：清理由 BaseException
        # 兜底，某些解释器会把 unlink 拦成 SystemExit（不属于 Exception）。
        try:
            leftover.unlink(missing_ok=True)
        except BaseException as exc:  # noqa: BLE001 - 清理路径，吞掉一切错误
            LOGGER.warning("转码中间文件删除失败，已忽略：%s（%s）", leftover, exc)


def _generate_output(
    llm: MockLlmAnalyzer | OpenAICompatibleAnalyzer | None,
    mode: AnalysisMode,
    transcript_plain: str,
    metadata: dict[str, str],
    comments_text: str | None = None,
    on_output: Callable[[str], None] | None = None,
) -> str:
    if mode == AnalysisMode.transcript:
        # 文字稿模式直接返回原文，跳过 LLM 调用（省时省钱）
        return transcript_plain
    if llm is None:
        raise RuntimeError("AI 分析模式缺少 LLM 分析器。")
    stream = getattr(llm, "analyze_stream", None)
    if on_output is not None and callable(stream):
        parts: list[str] = []
        last_reported = perf_counter()
        try:
            for text in stream(
                transcript_plain, mode, metadata=metadata,
                include_timestamps=_INCLUDE_TIMESTAMPS_IN_PROMPT, comments_text=comments_text,
            ):
                parts.append(text)
                if len(parts) == 1 or perf_counter() - last_reported >= 0.4:
                    on_output("".join(parts))
                    last_reported = perf_counter()
        finally:
            on_output("".join(parts))
        return "".join(parts)
    return llm.analyze(
        transcript_plain,
        mode,
        metadata=metadata,
        include_timestamps=_INCLUDE_TIMESTAMPS_IN_PROMPT,
        comments_text=comments_text,
    )


def _select_llm(
    request: AnalyzeRequest,
    use_mock: bool,
    runtime_settings: Settings,
) -> MockLlmAnalyzer | OpenAICompatibleAnalyzer | None:
    if request.mode == AnalysisMode.transcript:
        return None
    if use_mock:
        return MockLlmAnalyzer()
    if request.llm_api_key:
        return OpenAICompatibleAnalyzer(
            runtime_settings,
            provider=request.llm_provider,
            base_url=request.llm_base_url,
            model=request.llm_model,
            api_key=request.llm_api_key,
            protocol=request.llm_protocol,
        )
    from app.llm_settings import analyzer_for
    return analyzer_for(runtime_settings, request.client_id)


def _strip_markdown(line: str) -> str:
    """去掉行首的 Markdown 标记（标题井号、列表符号、引用）后返回。"""
    return line.strip().lstrip("#>-* ").strip()


def generate_result_title(output: str, mode: AnalysisMode, fallback: str | None = None) -> str:
    """从 AI 输出中提取一句话核心作为任务标题（对话摘要式命名）。

    优先级：
    1. 从输出中定位「一句话核心 / 核心观点 / 面试岗位」等摘要板块，取其后第一句；
    2. 兜底取输出中第一个非空标题行；
    3. 仍为空则用 fallback（媒体标题/文件名），再兜底用模式描述。
    """
    MAX_TITLE = 30
    mode_name = {
        AnalysisMode.summary: "AI 总结",
        AnalysisMode.transcript: "逐字稿",
        AnalysisMode.interview: "面经提取",
    }.get(mode, "任务")

    def clean(text: str) -> str:
        text = _strip_markdown(text).strip()
        if not text or text.startswith(("（", "(", "⚠️", "[")):
            return ""
        # 去掉常见占位提示行
        for head in ("不超过", "从文本", "提取", "按出现", "对应每个", "给出", "无"):
            if text.startswith(head):
                return ""
        text = " ".join(text.split())
        return text[:MAX_TITLE] + ("…" if len(text) > MAX_TITLE else "")

    # 1) 定位摘要板块
    markers = ("一句话核心", "核心观点", "面试岗位", "### 核心", "## 核心")
    for marker in markers:
        idx = output.find(marker)
        if idx == -1:
            continue
        tail = output[idx + len(marker):]
        for raw in tail.splitlines():
            candidate = clean(raw)
            if candidate:
                return candidate
        break

    # 2) 第一个非空标题行
    for raw in output.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#") and not stripped.startswith("# 转写"):
            candidate = clean(stripped)
            if candidate:
                return candidate

    # 3) 第一句非空文本
    for raw in output.splitlines():
        candidate = clean(raw)
        if candidate:
            return candidate

    # 4) 兜底
    fallback_name = clean(fallback or "") if fallback else ""
    return fallback_name or mode_name


def run_analysis_task(task_id: str, request: AnalyzeRequest, store: SQLiteTaskStore,
                      local_interactive: bool = False) -> None:
    pinned = execution_registry.current_generation(task_id)
    current = store.get(task_id)
    if current is None or current.status.value == "paused":
        drop_tracker(task_id)
        return
    gen = pinned if pinned is not None else current.run_generation
    if current.run_generation != gen:
        drop_tracker(task_id)
        return
    if not store.set_running(task_id, generation=gen):
        drop_tracker(task_id)
        return

    def guarded_update(partial: AnalysisResult) -> None:
        execution_registry.raise_if_stopped(task_id)
        if not store.set_partial_result(task_id, partial, generation=gen):
            raise TaskInterrupted("deleted" if store.get(task_id) is None else "paused")

    try:
        result = analyze(
            request, task_id, settings,
            on_update=guarded_update,
            store=store,
            owner_id=current.owner_id,
            current_task=current,
            write_result_file=False,
            local_interactive=local_interactive,
        )
        execution_registry.raise_if_stopped(task_id)
    except TaskInterrupted as exc:
        if exc.reason == "paused":
            store.set_paused(task_id, "任务已暂停，已完成进度已保留，点击继续即可恢复。", generation=gen)
    except VideoInsightError as exc:
        store.set_failed(task_id, str(exc), generation=gen)
    except Exception as exc:  # Keep background task failures visible to API clients.
        store.set_failed(task_id, f"未预期错误：{exc}", generation=gen)
    except BaseException as exc:  # noqa: BLE001
        LOGGER.error(
            "任务 %s 被非 Exception 异常击穿（不应到达这里）：%s", task_id, exc, exc_info=exc
        )
        store.set_failed(
            task_id,
            f"任务中断（{type(exc).__name__}）：{exc} · "
            + " | ".join(traceback.format_exception_only(type(exc), exc)).strip()[:300],
            generation=gen,
        )
    else:
        with task_io_lock(task_id):
            if store.set_succeeded(task_id, result, generation=gen):
                _write_result_json(settings.results_dir, task_id, result)
    finally:
        with task_io_lock(task_id):
            if store.get(task_id) is None:
                from app.cleanup import remove_task_artifacts
                remove_task_artifacts(settings, task_id)
        drop_tracker(task_id)


def run_file_analysis_task(
    task_id: str,
    request: AnalyzeRequest,
    media_path: Path,
    store: SQLiteTaskStore,
) -> None:
    pinned = execution_registry.current_generation(task_id)
    current = store.get(task_id)
    if current is None or current.status.value == "paused":
        drop_tracker(task_id)
        return
    gen = pinned if pinned is not None else current.run_generation
    if current.run_generation != gen:
        drop_tracker(task_id)
        return
    if not store.set_running(task_id, generation=gen):
        drop_tracker(task_id)
        return

    def guarded_update(partial: AnalysisResult) -> None:
        execution_registry.raise_if_stopped(task_id)
        if not store.set_partial_result(task_id, partial, generation=gen):
            raise TaskInterrupted("deleted" if store.get(task_id) is None else "paused")

    try:
        result = analyze_media_file(
            request, task_id, media_path, settings,
            on_update=guarded_update,
            current_task=current,
            write_result_file=False,
        )
        execution_registry.raise_if_stopped(task_id)
    except TaskInterrupted as exc:
        if exc.reason == "paused":
            store.set_paused(task_id, "任务已暂停，已完成进度已保留，点击继续即可恢复。", generation=gen)
    except VideoInsightError as exc:
        store.set_failed(task_id, str(exc), generation=gen)
    except Exception as exc:
        store.set_failed(task_id, f"未预期错误：{exc}", generation=gen)
    except BaseException as exc:  # noqa: BLE001
        LOGGER.error(
            "任务 %s 被非 Exception 异常击穿（不应到达这里）：%s", task_id, exc, exc_info=exc
        )
        store.set_failed(
            task_id,
            f"任务中断（{type(exc).__name__}）：{exc} · "
            + " | ".join(traceback.format_exception_only(type(exc), exc)).strip()[:300],
            generation=gen,
        )
    else:
        with task_io_lock(task_id):
            if store.set_succeeded(task_id, result, generation=gen):
                _write_result_json(settings.results_dir, task_id, result)
    finally:
        with task_io_lock(task_id):
            if store.get(task_id) is None:
                from app.cleanup import remove_task_artifacts
                remove_task_artifacts(settings, task_id)
        drop_tracker(task_id)


def _generate_live_output(
    result: AnalysisResult,
    llm: MockLlmAnalyzer | OpenAICompatibleAnalyzer | None,
    transcript_plain: str,
    metadata: dict[str, str],
    on_update: Callable[[AnalysisResult], None] | None,
    comments_text: str | None = None,
    task_id: str | None = None,
) -> None:
    last_saved = perf_counter()
    generation_started = last_saved
    first_output = False
    if task_id:
        execution_registry.raise_if_stopped(task_id)
    if on_update:
        on_update(result)

    def publish(output: str) -> None:
        nonlocal first_output, last_saved
        if task_id:
            execution_registry.raise_if_stopped(task_id)
        if output and not first_output:
            result.diagnostics["generation_first_content_seconds"] = round(perf_counter() - generation_started, 4)
            first_output = True
        result.output = output
        # Persist checkpoints, not individual tokens; reconnects can resume from SQLite.
        if on_update and perf_counter() - last_saved >= 0.4:
            on_update(result)
            last_saved = perf_counter()

    try:
        result.output = _generate_output(
            llm, result.mode, transcript_plain, metadata,
            comments_text=comments_text, on_output=publish if on_update else None,
        )
    finally:
        result.diagnostics["generation_seconds"] = round(perf_counter() - generation_started, 4)
        if on_update and not (task_id and execution_registry.is_stopped(task_id)):
            try:
                on_update(result)
            except TaskInterrupted:
                pass


def _image_audio_transcript(media, task_id: str, runtime_settings: Settings, use_mock: bool):
    """Bound optional ASR (including provider selection/retries) without blocking OCR.

    A non-cooperative SDK may finish after the deadline. Its daemon thread has no
    reporter or result callback, and its late result is never published.
    """
    execution_registry.raise_if_stopped(task_id)
    diagnostics = {"audio_used_for_transcript": False, "audio_asr_status": "none",
                   "transcribe_seconds": 0}
    started = None
    try:
        if media.audio_path is None or not media.audio_path.is_file() or media.audio_path.stat().st_size <= 0:
            return "", diagnostics, None
        started = perf_counter()
        timeout = min(getattr(runtime_settings, "image_ocr_timeout_seconds", 120), 90)
        audio_settings = replace(runtime_settings, asr_require_timestamps=False)
        future = Future()

        def transcribe():
            try:
                execution_registry.raise_if_stopped(task_id)
                audio_transcriber = select_transcriber(audio_settings, bool(use_mock))
                audio_segments = audio_transcriber.transcribe(media.audio_path, task_id, reporter=None)
                execution_registry.raise_if_stopped(task_id)
                future.set_result((audio_transcriber, audio_segments, perf_counter() - started))
            except BaseException as exc:
                future.set_exception(exc)

        context = copy_context()
        Thread(target=context.run, args=(transcribe,), name=f"image-audio-{task_id}", daemon=True).start()
        deadline = started + timeout
        while not future.done():
            execution_registry.raise_if_stopped(task_id)
            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise TimeoutError()
            try:
                future.result(timeout=min(remaining, .1))
            except TimeoutError:
                if future.done():
                    raise
        execution_registry.raise_if_stopped(task_id)
        audio_transcriber, audio_segments, elapsed = future.result()
        text = "\n".join(seg.text.strip() for seg in audio_segments if seg.text and seg.text.strip())
        diagnostics.update(audio_used_for_transcript=bool(text), audio_asr_status="ok" if text else "empty",
                           transcribe_seconds=round(elapsed, 2))
        duration = getattr(audio_transcriber, "last_duration", None)
        if duration is None:
            duration = media.duration
        if text:
            actual = getattr(audio_transcriber, "diagnostics", {}) or {}
            diagnostics.update(
                audio_asr_provider=actual.get("asr_provider") or ("mock" if use_mock else runtime_settings.asr_provider),
                audio_asr_model=actual.get("asr_model") or ("mock" if use_mock else runtime_settings.asr_model),
            )
        return text, diagnostics, duration
    except TaskInterrupted:
        raise
    except Exception as exc:
        diagnostics.update(audio_asr_status="failed",
                           audio_asr_error_category=getattr(exc, "category", None) or type(exc).__name__,
                           transcribe_seconds=round(perf_counter() - started, 2) if started is not None else 0)
        return "", diagnostics, None
    finally:
        execution_registry.raise_if_stopped(task_id)


def analyze(
    request: AnalyzeRequest,
    task_id: str,
    runtime_settings: Settings = settings,
    *,
    on_update: Callable[[AnalysisResult], None] | None = None,
    store: SQLiteTaskStore | None = None,
    owner_id: str | None = None,
    current_task: object | None = None,
    write_result_file: bool = True,
    local_interactive: bool = False,
) -> AnalysisResult:
    from app.asr_settings import task_settings
    runtime_settings = task_settings(runtime_settings, request)
    runtime_settings.ensure_dirs()
    use_mock = runtime_settings.mock_mode if request.use_mock is None else request.use_mock
    t0 = perf_counter()
    execution_registry.raise_if_stopped(task_id)
    reporter = ProgressReporter(task_id, request.mode.value, bool(use_mock)) if not use_mock else None
    canonical_url = cache_canonical_url(str(request.url))

    downloader = select_downloader(str(request.url), runtime_settings.tmp_dir, use_mock)

    comments: list[CommentItem] = []
    comments_source: str | None = None
    comment_job_id: str | None = None
    if request.with_comments and runtime_settings.comment_crawler_url and not use_mock:
        try:
            comment_job = start_for_analysis(str(request.url), request.client_id, runtime_settings,
                                             interactive=local_interactive)
            comment_job_id = comment_job["id"]
            comments_source = "完整评论正在后台逐页抓取，可在评论中心查看进度和导出（包含子评论）。"
        except Exception:
            comments_source = "评论后台任务暂未启动，请在评论中心重试；视频分析继续。"
    elif request.with_comments:
        comments, comments_source = fetch_comments_for_url(str(request.url), runtime_settings)
    comments_text = render_comments_block(comments) if comments else None

    # 1) Same-owner reuse lookup (own checkpoint -> historical transcript -> own/historical audio)
    require_ts = bool(runtime_settings.asr_require_timestamps)
    reuse_candidates = (
        store.find_reusable_tasks(owner_id, canonical_url, exclude_task_id=task_id)
        if (store is not None and owner_id and canonical_url)
        else []
    )
    reused_transcript, reused_media = resolve_reuse(
        reuse_candidates,
        current_task=current_task,  # type: ignore[arg-type]
        target_task_id=task_id,
        runtime_settings=runtime_settings,
        require_timestamps=require_ts,
        allow_mock=bool(use_mock),
        allow_transcript_reuse=not request.skip_transcript_reuse,
    )

    if reused_transcript is not None:
        execution_registry.raise_if_stopped(task_id)
        if reporter:
            reporter.mark_download_done(reused_transcript.media_duration)
            reporter.mark_transcribe_done(0, reused_transcript.media_duration)
            reporter.mark_analyzing()
        transcript_plain = (
            format_transcript(reused_transcript.segments, include_timestamps=False)
            if reused_transcript.segments
            else reused_transcript.transcript
        )
        metadata = _build_metadata(
            title=reused_transcript.media.title,
            author=reused_transcript.media.author,
            duration=reused_transcript.media.duration,
            url=reused_transcript.media.source_url,
            source_kind=reused_transcript.media.source_kind,
            image_count=reused_transcript.media.image_count,
            audio_used_for_transcript=reused_transcript.audio_used_for_transcript,
        )
        result = AnalysisResult(
            mode=request.mode,
            transcript=reused_transcript.transcript,
            segments=reused_transcript.segments if reused_transcript.asr_timestamps else [],
            output="",
            media=reused_transcript.media,
            comments=comments or None,
            diagnostics={
                "transcript_complete": True,
                "canonical_url": canonical_url,
                "reused_transcript_from": reused_transcript.source_task_id,
                "skipped_stages": ["download", "transcode", "asr"],
                "download_seconds": 0.0,
                "transcribe_seconds": 0.0,
                "mock_mode": use_mock,
                "asr_provider": reused_transcript.asr_provider or ("mock" if use_mock else runtime_settings.asr_provider),
                "asr_model": reused_transcript.asr_model or ("mock" if use_mock else runtime_settings.asr_model),
                "asr_timestamps": reused_transcript.asr_timestamps,
                "audio_used_for_transcript": reused_transcript.audio_used_for_transcript,
                "audio_asr_provider": reused_transcript.audio_asr_provider,
                "audio_asr_model": reused_transcript.audio_asr_model,
                "audio_asr_status": reused_transcript.audio_asr_status,
                "ocr_seconds": reused_transcript.ocr_seconds,
                "comments_source": comments_source,
                "comment_job_id": comment_job_id,
                "comment_count": len(comments),
                "media_duration_seconds": reused_transcript.media_duration,
            },
        )
        if on_update:
            on_update(result)
        llm = _select_llm(request, use_mock, runtime_settings)
        _generate_live_output(
            result, llm, transcript_plain, metadata, on_update,
            None if reused_transcript.media.source_kind == "image_post" else comments_text,
            task_id=task_id,
        )
        _finalize_result(runtime_settings.results_dir, task_id, result, t0, write_file=write_result_file)
        if reporter:
            reporter.mark_done()
        return result

    if reused_media is None and isinstance(downloader, YtDlpDownloader) and is_bilibili_video_url(request.url):
        execution_registry.raise_if_stopped(task_id)
        captions = downloader.get_bilibili_subtitle(request.url, task_id)
        if captions:
            if reporter:
                reporter.mark_download_done(captions.media.duration)
                reporter.mark_transcribe_done(0, captions.media.duration)
                reporter.mark_analyzing()
            result = _subtitle_result(request.mode, captions.segments, captions.media, use_mock=use_mock)
            result.comments = comments or None
            result.diagnostics.update(
                canonical_url=canonical_url,
                transcript_source="bilibili_subtitle", subtitle_language=captions.language,
                comments_source=comments_source, comment_job_id=comment_job_id, comment_count=len(comments),
                media_duration_seconds=captions.media.duration,
            )
            if on_update:
                on_update(result)
            llm = _select_llm(request, use_mock, runtime_settings)
            metadata = _build_metadata(title=captions.media.title, author=captions.media.author,
                                       duration=captions.media.duration, url=captions.media.source_url,
                                       source_kind=captions.media.source_kind)
            _generate_live_output(result, llm, "\n".join(s.text for s in result.segments),
                                  metadata, on_update, comments_text, task_id=task_id)
            _finalize_result(runtime_settings.results_dir, task_id, result, t0, write_file=write_result_file)
            if reporter:
                reporter.mark_done()
            return result

    execution_registry.raise_if_stopped(task_id)
    download_started = perf_counter()
    reused_media_from: str | None = None
    if reused_media is not None:
        from app.adapters.downloader import DownloadedMedia
        media = DownloadedMedia(
            audio_path=reused_media.audio_path,
            title=reused_media.media.title,
            author=reused_media.media.author,
            duration=reused_media.media.duration,
            source_url=reused_media.media.source_url,
            source_kind=reused_media.media.source_kind,
        )
        reused_media_from = reused_media.source_task_id
        download_seconds = 0.0
    else:
        media = downloader.download_audio(str(request.url), task_id)
        download_seconds = perf_counter() - download_started
    execution_registry.raise_if_stopped(task_id)

    safe_source_url = (
        media.source_url
        if media.source_url.startswith("upload://")
        else (cache_canonical_url(media.source_url) or media.source_url)
    )
    image_paths = []
    if getattr(media, 'image_sources', ()):
        from app.adapters.image_ocr import ImagePostTranscriber, download_post_images
        image_paths = download_post_images(media.image_sources, runtime_settings.tmp_dir / task_id / 'images')
        transcriber = ImagePostTranscriber(runtime_settings, image_paths, caption=media.title or '')
    else:
        # Persist download checkpoint BEFORE select_transcriber so ASR config/cost errors never lose downloaded audio.
        if on_update and media.audio_path is not None:
            download_checkpoint = AnalysisResult(
                mode=request.mode,
                transcript="",
                segments=[],
                output="",
                media=MediaInfo(
                    audio_path=str(media.audio_path),
                    title=media.title,
                    author=media.author,
                    duration=media.duration,
                    source_url=safe_source_url,
                    source_kind="video",
                ),
                comments=comments or None,
                diagnostics={
                    "download_complete": True,
                    "transcript_complete": False,
                    "canonical_url": canonical_url,
                    "mock_mode": use_mock,
                    "reused_media_from": reused_media_from,
                    "download_seconds": round(download_seconds, 4),
                },
            )
            on_update(download_checkpoint)
        transcriber = select_transcriber(runtime_settings, bool(use_mock))

    if reporter is not None:
        reporter.mark_download_done(None if image_paths else media.duration)
    execution_registry.raise_if_stopped(task_id)
    asr_start = perf_counter()
    segments = transcriber.transcribe(media.audio_path, task_id, reporter=reporter)
    transcribe_seconds = perf_counter() - asr_start
    execution_registry.raise_if_stopped(task_id)
    media_duration = None if image_paths else (transcriber.last_duration if transcriber.last_duration is not None else media.duration)
    if reporter is not None:
        reporter.mark_transcribe_done(transcribe_seconds, media_duration)
    audio_diagnostics = {}
    ocr_seconds = transcribe_seconds if image_paths else None
    if image_paths:
        transcript = transcript_plain = '\n\n'.join(segment.text for segment in segments)
        # A pause or interrupted provider must not lose already recognized images.
        if on_update:
            on_update(AnalysisResult(
                mode=request.mode, transcript=transcript, segments=[], output="",
                media=MediaInfo(audio_path=str(media.audio_path) if media.audio_path else None,
                    title=media.title, author=media.author, duration=media.duration, source_url=safe_source_url,
                    source_kind="image_post", image_count=len(image_paths), image_paths=[str(p) for p in image_paths]),
                diagnostics={**(getattr(transcriber, "diagnostics", {}) or {}),
                    "transcript_complete": False, "download_complete": True, "asr_timestamps": False,
                    "audio_used_for_transcript": False, "audio_asr_status": "pending",
                    "ocr_seconds": round(ocr_seconds, 2), "canonical_url": canonical_url,
                    "mock_mode": use_mock, "comment_job_id": comment_job_id},
            ))
        audio_text, audio_diagnostics, media_duration = _image_audio_transcript(
            media, task_id, runtime_settings, bool(use_mock))
        transcribe_seconds = audio_diagnostics["transcribe_seconds"]
        if audio_text:
            transcript += '\n\n[配乐/语音逐字稿]\n' + audio_text
            transcript_plain = transcript
    else:
        transcript = format_transcript(segments, include_timestamps=getattr(transcriber, "timestamps", True))
        transcript_plain = format_transcript(segments, include_timestamps=False)
    _discard_transcode_intermediate(media.audio_path, task_id)
    metadata = _build_metadata(
        title=media.title,
        author=media.author,
        duration=media.duration,
        url=str(request.url),
        source_kind='image_post' if image_paths else 'video',
        image_count=len(image_paths),
        audio_used_for_transcript=bool(audio_diagnostics.get("audio_used_for_transcript")),
    )

    if reporter is not None:
        reporter.mark_analyzing()
    media_info = MediaInfo(
        audio_path=str(media.audio_path) if media.audio_path else None,
        title=media.title,
        author=media.author,
        duration=media.duration,
        source_url=safe_source_url,
        source_kind='image_post' if image_paths else 'video',
        image_count=len(image_paths),
        image_paths=[str(p) for p in image_paths],
    )
    extra_diag = getattr(transcriber, "diagnostics", {}) or {}
    result = AnalysisResult(
        mode=request.mode,
        transcript=transcript,
        segments=segments if not image_paths and getattr(transcriber, "timestamps", True) else [],
        output="",
        media=media_info,
        comments=comments or None,
        diagnostics={
            "download_complete": True,
            "transcript_complete": True,
            "canonical_url": canonical_url,
            "reused_media_from": reused_media_from,
            "skipped_stages": ["download"] if reused_media_from else [],
            "download_seconds": round(download_seconds, 4),
            "transcode_seconds": None,
            "mock_mode": use_mock,
            "asr_provider": "mock" if use_mock else runtime_settings.asr_provider,
            "asr_model": "mock" if use_mock else runtime_settings.asr_model,
            "asr_timestamps": getattr(transcriber, "timestamps", True),
            **extra_diag,
            **audio_diagnostics,
            **({"asr_timestamps": False} if image_paths else {}),
            "comments_source": comments_source,
            "comment_job_id": comment_job_id,
            "comment_count": len(comments),
            "media_duration_seconds": round(media_duration, 2) if media_duration is not None else None,
            "transcribe_seconds": round(transcribe_seconds, 2),
            "ocr_seconds": round(ocr_seconds, 2) if ocr_seconds is not None else None,
            "total_seconds": round(perf_counter() - t0, 2),
            "asr_speed_x": (
                round(media_duration / transcribe_seconds, 2)
                if media_duration and transcribe_seconds
                else None
            ),
        },
    )
    # Persist completed transcript BEFORE initializing LLM so quota/key failures preserve transcript!
    if on_update:
        on_update(result)
    llm = _select_llm(request, use_mock, runtime_settings)
    _generate_live_output(result, llm, transcript_plain, metadata, on_update, None if image_paths else comments_text, task_id=task_id)
    _finalize_result(runtime_settings.results_dir, task_id, result, t0, write_file=write_result_file)

    if reporter is not None:
        reporter.mark_done()
    _log_timing(task_id, media_duration, transcribe_seconds, perf_counter() - t0)
    return result


def _subtitle_result(
    mode: AnalysisMode, segments: list[TranscriptSegment], media: MediaInfo, *, use_mock: bool,
) -> AnalysisResult:
    return AnalysisResult(
        mode=mode,
        transcript="\n".join(f"[{s.start:.3f}-{s.end:.3f}] {s.text}" for s in segments),
        segments=segments, output="",
        media=media,
        diagnostics={
            "transcript_complete": True, "asr_timestamps": True,
            "skipped_stages": ["download", "transcode", "asr"], "mock_mode": use_mock,
        },
    )


def _analyze_subtitle_file(
    request: AnalyzeRequest, task_id: str, path: Path, runtime_settings: Settings,
    on_update: Callable[[AnalysisResult], None] | None, *, write_result_file: bool = True,
) -> AnalysisResult:
    started = perf_counter()
    segments = read_subtitles(path)
    use_mock = runtime_settings.mock_mode if request.use_mock is None else request.use_mock
    media = MediaInfo(title=path.name, source_url=request.url, source_kind="subtitle")
    result = _subtitle_result(request.mode, segments, media, use_mock=use_mock)
    result.diagnostics["source"] = "upload"
    try:
        llm = _select_llm(request, use_mock, runtime_settings)
    except Exception:
        if on_update:
            on_update(result)  # Preserve the transcript for regeneration even if model setup fails.
        raise
    metadata = _build_metadata(title=path.name, author=None, duration=None,
                               url=request.url, source_kind="subtitle")
    _generate_live_output(result, llm, "\n".join(s.text for s in segments), metadata, on_update, task_id=task_id)
    _finalize_result(runtime_settings.results_dir, task_id, result, started, write_file=write_result_file)
    return result


def analyze_media_file(
    request: AnalyzeRequest,
    task_id: str,
    media_path: Path,
    runtime_settings: Settings = settings,
    *,
    on_update: Callable[[AnalysisResult], None] | None = None,
    current_task: object | None = None,
    write_result_file: bool = True,
) -> AnalysisResult:
    if is_subtitle_file(media_path):
        return _analyze_subtitle_file(request, task_id, media_path, runtime_settings, on_update, write_result_file=write_result_file)

    from app.asr_settings import task_settings
    runtime_settings = task_settings(runtime_settings, request)
    runtime_settings.ensure_dirs()
    use_mock = runtime_settings.mock_mode if request.use_mock is None else request.use_mock
    t0 = perf_counter()
    execution_registry.raise_if_stopped(task_id)
    reporter = (
        ProgressReporter(
            task_id,
            request.mode.value,
            bool(use_mock),
            download_required=False,
        )
        if not use_mock
        else None
    )
    if reporter is not None:
        reporter.mark_download_done(None)

    # Reuse own transcript checkpoint if resuming a paused uploaded-file task.
    own_result = getattr(current_task, "result", None) if current_task is not None else None
    require_ts = bool(runtime_settings.asr_require_timestamps)
    own_has_ts = bool(
        own_result
        and own_result.diagnostics.get("asr_timestamps") is True
        and own_result.segments
        and all(s.end > s.start for s in own_result.segments)
    )
    if (own_result is not None and own_result.diagnostics.get("transcript_complete") is True
            and own_result.transcript.strip() and not request.skip_transcript_reuse
            and (not require_ts or own_has_ts)):
        if reporter is not None:
            reporter.mark_transcribe_done(0, own_result.diagnostics.get("media_duration_seconds"))
            reporter.mark_analyzing()
        transcript_plain = (
            format_transcript(own_result.segments, include_timestamps=False)
            if own_result.segments
            else own_result.transcript
        )
        metadata = _build_metadata(title=media_path.name, author=None, duration=None, url=str(request.url))
        result = own_result.model_copy(update={"mode": request.mode, "output": ""})
        if on_update:
            on_update(result)
        llm = _select_llm(request, use_mock, runtime_settings)
        _generate_live_output(result, llm, transcript_plain, metadata, on_update, task_id=task_id)
        _finalize_result(runtime_settings.results_dir, task_id, result, t0, write_file=write_result_file)
        if reporter is not None:
            reporter.mark_done()
        return result

    transcriber = select_transcriber(runtime_settings, bool(use_mock))

    asr_start = perf_counter()
    segments = transcriber.transcribe(media_path, task_id, reporter=reporter)
    transcribe_seconds = perf_counter() - asr_start
    execution_registry.raise_if_stopped(task_id)
    media_duration = transcriber.last_duration
    if reporter is not None:
        reporter.mark_transcribe_done(transcribe_seconds, media_duration)
    _discard_transcode_intermediate(media_path, task_id)
    transcript = format_transcript(segments, include_timestamps=getattr(transcriber, "timestamps", True))
    transcript_plain = format_transcript(segments, include_timestamps=False)
    metadata = _build_metadata(
        title=media_path.name,
        author=None,
        duration=None,
        url=str(request.url),
    )
    if reporter is not None:
        reporter.mark_analyzing()
    media_info = MediaInfo(
        audio_path=str(media_path),
        title=media_path.name,
        author=None,
        duration=None,
        source_url=str(request.url),
    )
    result = AnalysisResult(
        mode=request.mode,
        transcript=transcript,
        segments=segments if getattr(transcriber, "timestamps", True) else [],
        output="",
        media=media_info,
        diagnostics={
            "transcript_complete": True,
            "download_seconds": None,
            "transcode_seconds": None,
            "mock_mode": use_mock,
            "asr_provider": "mock" if use_mock else runtime_settings.asr_provider,
            "asr_model": "mock" if use_mock else runtime_settings.asr_model,
            "asr_timestamps": getattr(transcriber, "timestamps", True),
            **getattr(transcriber, "diagnostics", {}),
            "source": "upload",
            "media_duration_seconds": round(media_duration, 2) if media_duration is not None else None,
            "transcribe_seconds": round(transcribe_seconds, 2),
            "total_seconds": round(perf_counter() - t0, 2),
            "asr_speed_x": (
                round(media_duration / transcribe_seconds, 2)
                if media_duration and transcribe_seconds
                else None
            ),
        },
    )
    if on_update:
        on_update(result)
    llm = _select_llm(request, use_mock, runtime_settings)
    _generate_live_output(result, llm, transcript_plain, metadata, on_update, task_id=task_id)
    _finalize_result(runtime_settings.results_dir, task_id, result, t0, write_file=write_result_file)

    if reporter is not None:
        reporter.mark_done()
    _log_timing(task_id, media_duration, transcribe_seconds, perf_counter() - t0)
    return result


def _finalize_result(results_dir: Path, task_id: str, result: AnalysisResult, started: float, *, write_file: bool = True) -> None:
    result.diagnostics["total_seconds"] = round(perf_counter() - started, 2)
    result.title = generate_result_title(result.output, result.mode, fallback=result.media.title)
    if write_file:
        _write_result_json(results_dir, task_id, result)


def _write_result_json(results_dir: Path, task_id: str, result: AnalysisResult) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    result_path = results_dir / f"{task_id}.json"
    result.artifacts["result_json"] = str(result_path)
    result_path.write_text(
        json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    invalidate_calibration(results_dir)


def _save_completed_result(results_dir: Path, task_id: str, result: AnalysisResult, started: float) -> None:
    _finalize_result(results_dir, task_id, result, started, write_file=True)


def _log_timing(
    task_id: str,
    media_duration: float | None,
    transcribe_seconds: float,
    total_seconds: float,
) -> None:
    """把「视频总时长 / 转写用时 / 总用时」打到服务日志，方便量化提速效果。"""
    speed = f"，约 {media_duration / transcribe_seconds:.1f}× 实时" if media_duration and transcribe_seconds else ""
    LOGGER.info(
        "任务 %s 完成：视频时长 %.1fs，转写用时 %.1fs，总用时 %.1fs%s",
        task_id,
        media_duration or 0.0,
        transcribe_seconds,
        total_seconds,
        speed,
    )
