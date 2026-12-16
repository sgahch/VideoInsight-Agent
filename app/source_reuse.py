"""Owner-scoped media and transcript reuse cache helpers."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.config import Settings
from app.media_urls import canonical_media_url
from app.schemas import AnalysisResult, MediaInfo, TaskRecord, TranscriptSegment
from app.url_safety import UnsafeURL


_STRIP_QUERY_KEYS = frozenset({
    "spm_id_from", "from_spmid", "vd_source", "share_source", "share_medium",
    "share_plat", "share_session_id", "share_tag", "bbid", "ts", "xsec_token",
    "xsec_source", "utm_source", "utm_medium", "utm_campaign", "feature", "si",
})


def cache_canonical_url(raw_url: str) -> str:
    """Produce a stable, secret-free canonical URL key for same-owner reuse."""
    text = (raw_url or "").strip()
    if not text or text.startswith(("upload://", "regenerate://")):
        return ""
    try:
        normalized = canonical_media_url(text, resolve_short=False)
    except (UnsafeURL, ValueError):
        normalized = text
    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _STRIP_QUERY_KEYS
    ]
    kept.sort()
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        path,
        urlencode(kept),
        "",
    ))


def _is_safe_reusable_file(path: Path, runtime_settings: Settings, source_task_id: str) -> bool:
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            return False
    except OSError:
        return False
    if resolved.name.endswith((".part", ".tmp", ".ytdl")) or "-16k.wav" in resolved.name or "-provider-16k.wav" in resolved.name:
        return False
    allowed_roots = (
        (runtime_settings.tmp_dir / source_task_id).resolve(),
        (runtime_settings.media_dir / source_task_id).resolve(),
    )
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def copy_reusable_media(source_path: Path, target_task_id: str, runtime_settings: Settings, source_task_id: str) -> Path | None:
    """Copy a validated media file into the target task's isolated tmp directory."""
    if not _is_safe_reusable_file(source_path, runtime_settings, source_task_id):
        return None
    try:
        target_dir = runtime_settings.tmp_dir / target_task_id
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / source_path.name
        if source_path.resolve() == dest.resolve():
            return dest
        shutil.copy2(source_path, dest)
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
    except OSError:
        return None
    return None


@dataclass(frozen=True)
class ReusedTranscript:
    source_task_id: str
    transcript: str
    segments: list[TranscriptSegment]
    media: MediaInfo
    asr_timestamps: bool
    asr_provider: str | None
    asr_model: str | None
    media_duration: float | None
    audio_used_for_transcript: bool = False
    audio_asr_provider: str | None = None
    audio_asr_model: str | None = None
    audio_asr_status: str | None = None
    ocr_seconds: float | None = None


@dataclass(frozen=True)
class ReusedMedia:
    source_task_id: str
    audio_path: Path
    media: MediaInfo


def _has_usable_transcript(task: TaskRecord, *, require_timestamps: bool, allow_mock: bool) -> bool:
    result = task.result
    if result is None or not result.transcript.strip():
        return False
    if not allow_mock and result.diagnostics.get("mock_mode") is True:
        return False
    complete = task.status.value == "succeeded" or result.diagnostics.get("transcript_complete") is True
    if not complete:
        return False
    if (result.media.source_kind == "image_post"
            and result.diagnostics.get("audio_used_for_transcript") is False
            and result.diagnostics.get("audio_asr_status") is None):
        return False
    if require_timestamps and result.media.source_kind != "image_post":
        has_real_timestamps = bool(
            result.diagnostics.get("asr_timestamps") is True
            and any(s.end > s.start for s in result.segments)
        )
        if not has_real_timestamps:
            return False
    return True


def _reusable_audio_path(task: TaskRecord, runtime_settings: Settings) -> Path | None:
    result = task.result
    if result is None or not result.media.audio_path:
        return None
    if result.media.source_kind == "image_post":
        return None
    candidate = Path(result.media.audio_path)
    if _is_safe_reusable_file(candidate, runtime_settings, task.task_id):
        return candidate
    return None


def resolve_reuse(
    candidates: list[TaskRecord],
    *,
    current_task: TaskRecord | None,
    target_task_id: str,
    runtime_settings: Settings,
    require_timestamps: bool,
    allow_mock: bool,
    allow_transcript_reuse: bool = True,
) -> tuple[ReusedTranscript | None, ReusedMedia | None]:
    """Select the highest-value reusable checkpoint in strict priority order:
    1. Current task's own transcript checkpoint
    2. Same-owner historical complete transcript
    3. Current task's own downloaded audio
    4. Same-owner historical downloaded audio
    """
    ordered = ([current_task] if current_task is not None else []) + [
        c for c in candidates if current_task is None or c.task_id != current_task.task_id
    ]
    if allow_transcript_reuse:
        for source in ordered:
            if not _has_usable_transcript(source, require_timestamps=require_timestamps, allow_mock=allow_mock):
                continue
            assert source.result is not None
            copied_audio: Path | None = None
            raw_audio = _reusable_audio_path(source, runtime_settings)
            if raw_audio is not None:
                copied_audio = copy_reusable_media(raw_audio, target_task_id, runtime_settings, source.task_id)
            safe_url = cache_canonical_url(source.result.media.source_url) or source.result.media.source_url
            media = source.result.media.model_copy(update={
                "audio_path": str(copied_audio) if copied_audio else None,
                "source_url": safe_url,
                "image_paths": [],
            })
            diag = source.result.diagnostics
            return ReusedTranscript(
                source_task_id=source.task_id,
                transcript=source.result.transcript,
                segments=list(source.result.segments),
                media=media,
                asr_timestamps=bool(diag.get("asr_timestamps", bool(source.result.segments))),
                asr_provider=diag.get("asr_provider"),
                asr_model=diag.get("asr_model"),
                media_duration=diag.get("media_duration_seconds") or source.result.media.duration,
                audio_used_for_transcript=bool(diag.get("audio_used_for_transcript")),
                audio_asr_provider=diag.get("audio_asr_provider"),
                audio_asr_model=diag.get("audio_asr_model"),
                audio_asr_status=diag.get("audio_asr_status"),
                ocr_seconds=diag.get("ocr_seconds"),
            ), None

    for source in ordered:
        if source.result is None:
            continue
        if not allow_mock and source.result.diagnostics.get("mock_mode") is True:
            continue
        raw_audio = _reusable_audio_path(source, runtime_settings)
        if raw_audio is None:
            continue
        copied = copy_reusable_media(raw_audio, target_task_id, runtime_settings, source.task_id)
        if copied is None:
            continue
        safe_url = cache_canonical_url(source.result.media.source_url) or source.result.media.source_url
        media = source.result.media.model_copy(update={
            "audio_path": str(copied),
            "source_url": safe_url,
            "image_paths": [],
        })
        return None, ReusedMedia(source_task_id=source.task_id, audio_path=copied, media=media)

    return None, None
