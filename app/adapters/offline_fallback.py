"""Automatic zero-cost offline Whisper fallback when cloud free ASR is rate-limited or unavailable."""
from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path

from app.adapters.multi_asr import ProviderError, UnifiedTranscriber, offline_configuration_issue
from app.config import Settings
from app.errors import VideoInsightError
from app.schemas import TranscriptSegment
from app.task_control import TaskInterrupted

LOGGER = logging.getLogger(__name__)

_FALLBACK_CATEGORIES = frozenset({"quota", "timeout", "network"})
_REJECT_CATEGORIES = frozenset({"authentication", "access", "configuration", "cost_policy", "capability", "input", "size"})


def _should_fall_back_offline(error: BaseException) -> tuple[bool, str]:
    if isinstance(error, TaskInterrupted):
        return False, ""
    category = getattr(error, "category", None)
    status = getattr(error, "status_code", None)
    if category in _REJECT_CATEGORIES:
        return False, ""
    if category in _FALLBACK_CATEGORIES:
        return True, str(category)
    if isinstance(status, int) and (status == 429 or 500 <= status <= 599):
        return True, "quota" if status == 429 else f"http_{status}"
    return False, ""


def run_offline_whisper(
    settings: Settings,
    audio_path: Path,
    task_id: str,
    *,
    reason: str,
    primary_provider: str | None = None,
    reporter: object | None = None,
) -> tuple[list[TranscriptSegment], float | None, dict]:
    offline_settings = replace(
        settings,
        asr_provider="faster_whisper",
        asr_require_timestamps=True,
        asr_free_only=True,
    )
    local_adapter = UnifiedTranscriber(offline_settings)
    segments = local_adapter.transcribe(audio_path, task_id, reporter=reporter)
    diagnostics = dict(getattr(local_adapter, "diagnostics", {}))
    diagnostics.update(
        asr_primary_provider=primary_provider or settings.asr_provider,
        asr_provider="faster_whisper",
        asr_model=offline_settings.offline_asr_model,
        asr_fallback_provider="faster_whisper",
        asr_fallback_reason=reason,
        asr_timestamps=True,
    )
    return segments, local_adapter.last_duration, diagnostics


class FreeOfflineFallback:
    """Run the selected cloud ASR once; on 429/5xx/network/timeout fall back to local faster_whisper.

    Never uploads audio to a second cloud provider and never recurses into select_transcriber().
    """

    def __init__(self, primary, settings: Settings) -> None:
        self.primary = primary
        self.settings = settings
        self.last_duration: float | None = None
        self.timestamps: bool = getattr(primary, "timestamps", True)
        self.diagnostics: dict = {}

    def transcribe(
        self,
        audio_path: Path | None,
        task_id: str,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        try:
            segments = self.primary.transcribe(audio_path, task_id, reporter=reporter)
            self.last_duration = getattr(self.primary, "last_duration", None)
            self.timestamps = getattr(self.primary, "timestamps", True)
            self.diagnostics.update(getattr(self.primary, "diagnostics", {}))
            return segments
        except TaskInterrupted:
            raise
        except VideoInsightError as error:
            if audio_path is None or getattr(error, "category", None) == "input":
                raise
            eligible, reason = _should_fall_back_offline(error)
            if not eligible or offline_configuration_issue(self.settings) is not None:
                raise
            LOGGER.warning(
                "Primary ASR (%s) failed with %s; falling back to free offline faster_whisper for task %s",
                self.settings.asr_provider,
                reason,
                task_id,
            )
            segments, duration, diag = run_offline_whisper(
                self.settings, audio_path, task_id,
                reason=reason, primary_provider=self.settings.asr_provider, reporter=reporter,
            )
            self.last_duration = duration
            self.timestamps = True
            self.diagnostics.update(diag)
            return segments
