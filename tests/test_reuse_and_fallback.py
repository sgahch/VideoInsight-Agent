from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from app import workflow
from app.adapters.downloader import DownloadedMedia
from app.adapters.multi_asr import ProviderError
from app.adapters.offline_fallback import FreeOfflineFallback
from app.config import Settings
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo, TaskStatus, TranscriptSegment
from app.source_reuse import cache_canonical_url, resolve_reuse
from app.task_store import SQLiteTaskStore


def test_canonical_url_strips_tracking_keeps_bilibili_part():
    u1 = "https://www.bilibili.com/video/BV1fZPQzuERu/?p=2&spm_id_from=333.1007"
    u2 = "https://www.bilibili.com/video/BV1fZPQzuERu?vd_source=abc&p=2"
    u3 = "https://www.bilibili.com/video/BV1fZPQzuERu?p=3"
    assert cache_canonical_url(u1) == cache_canonical_url(u2)
    assert cache_canonical_url(u1) != cache_canonical_url(u3)
    assert "xsec_token" not in cache_canonical_url("https://www.xiaohongshu.com/explore/123?xsec_token=secret")


def test_same_owner_reuses_downloaded_audio_and_transcript_while_isolating_owners(tmp_path, monkeypatch):
    cfg = Settings(
        db_path=tmp_path / "tasks.db",
        tmp_dir=tmp_path / "tmp",
        results_dir=tmp_path / "results",
        media_dir=tmp_path / "media",
        mock_mode=False,
    )
    cfg.ensure_dirs()
    store = SQLiteTaskStore(cfg.db_path)

    # Seed a failed task for Alice that already downloaded audio (ASR failed with 429).
    url = "https://www.bilibili.com/video/BV1fZPQzuERu?p=1&spm_id_from=track"
    t1 = store.create(AnalyzeRequest(url=url, mode=AnalysisMode.summary, use_mock=False, client_id="alice"), owner_id="alice")
    audio_file = cfg.tmp_dir / t1.task_id / "BV1fZPQzuERu.mp3"
    audio_file.parent.mkdir(parents=True, exist_ok=True)
    audio_file.write_bytes(b"ID3-fake-mp3-data")
    store.set_partial_result(t1.task_id, AnalysisResult(
        mode=AnalysisMode.summary, transcript="", segments=[], output="",
        media=MediaInfo(audio_path=str(audio_file), title="开源整理工具", duration=120.0, source_url=url),
        diagnostics={"download_complete": True, "transcript_complete": False, "mock_mode": False},
    ))
    store.set_failed(t1.task_id, "ASR [quota] siliconflow HTTP 429")

    # Bob must NOT reuse Alice's audio; anonymous owner must NOT reuse cache.
    canonical = cache_canonical_url(url)
    assert store.find_reusable_tasks("bob", canonical) == []
    assert store.find_reusable_tasks(None, canonical) == []

    # Alice creates a new task for the same video with different tracking params -> audio is reused!
    t2 = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1fZPQzuERu?p=1", mode=AnalysisMode.summary, use_mock=False, client_id="alice"), owner_id="alice")
    candidates = store.find_reusable_tasks("alice", canonical, exclude_task_id=t2.task_id)
    reused_tr, reused_media = resolve_reuse(
        candidates, current_task=t2, target_task_id=t2.task_id,
        runtime_settings=cfg, require_timestamps=False, allow_mock=False,
    )
    assert reused_tr is None
    assert reused_media is not None
    assert reused_media.source_task_id == t1.task_id
    assert reused_media.audio_path.is_file()
    assert reused_media.audio_path.parent == cfg.tmp_dir / t2.task_id

    # Deleting old task t1 must NOT break copied file in t2!
    audio_file.unlink()
    assert reused_media.audio_path.is_file()

    # Now mark t2 with completed transcript (LLM failed due to quota) -> t3 reuses transcript directly!
    store.set_partial_result(t2.task_id, AnalysisResult(
        mode=AnalysisMode.summary,
        transcript="[00:00-00:10] 这是完整逐字稿。",
        segments=[TranscriptSegment(start=0.0, end=10.0, text="这是完整逐字稿。")],
        output="",
        media=MediaInfo(audio_path=str(reused_media.audio_path), title="开源整理工具", duration=120.0, source_url=url),
        diagnostics={"download_complete": True, "transcript_complete": True, "asr_timestamps": True, "mock_mode": False},
    ))
    store.set_failed(t2.task_id, "LLM 额度不足")

    t3 = store.create(AnalyzeRequest(url=url, mode=AnalysisMode.summary, use_mock=False, client_id="alice"), owner_id="alice")
    reused_tr3, reused_media3 = resolve_reuse(
        store.find_reusable_tasks("alice", canonical, exclude_task_id=t3.task_id),
        current_task=t3, target_task_id=t3.task_id,
        runtime_settings=cfg, require_timestamps=True, allow_mock=False,
    )
    assert reused_media3 is None
    assert reused_tr3 is not None
    assert reused_tr3.source_task_id == t2.task_id
    assert "完整逐字稿" in reused_tr3.transcript


def test_offline_fallback_recovers_from_429_and_preserves_401(tmp_path, monkeypatch):
    audio = tmp_path / "sample.mp3"
    audio.write_bytes(b"fake")
    cfg = replace(Settings(), asr_provider="siliconflow")

    class RateLimitedCloud:
        timestamps = False
        last_duration = None
        diagnostics = {}
        calls = 0

        def transcribe(self, audio_path, task_id, reporter=None):
            self.calls += 1
            raise ProviderError("quota", "siliconflow HTTP 429", status_code=429)

    class FakeLocalWhisper:
        def __init__(self, settings):
            assert settings.asr_provider == "faster_whisper"
            self.last_duration = 42.0
            self.timestamps = True
            self.diagnostics = {"asr_devices": ["cpu"]}

        def transcribe(self, audio_path, task_id, reporter=None):
            return [TranscriptSegment(start=0.0, end=3.5, text="本地免费兜底转写成功")]

    monkeypatch.setattr("app.adapters.offline_fallback.offline_configuration_issue", lambda s: None)
    monkeypatch.setattr("app.adapters.offline_fallback.UnifiedTranscriber", FakeLocalWhisper)

    primary = RateLimitedCloud()
    wrapper = FreeOfflineFallback(primary, cfg)
    segments = wrapper.transcribe(audio, "t-429")
    assert primary.calls == 1
    assert len(segments) == 1 and segments[0].text == "本地免费兜底转写成功"
    assert wrapper.timestamps is True
    assert wrapper.last_duration == 42.0
    assert wrapper.diagnostics["asr_fallback_provider"] == "faster_whisper"
    assert wrapper.diagnostics["asr_fallback_reason"] == "quota"

    # 401 authentication errors must NOT silently fall back.
    class AuthErrorCloud:
        timestamps = False
        def transcribe(self, audio_path, task_id, reporter=None):
            raise ProviderError("authentication", "siliconflow HTTP 401", status_code=401)

    with pytest.raises(ProviderError) as exc:
        FreeOfflineFallback(AuthErrorCloud(), cfg).transcribe(audio, "t-401")
    assert exc.value.category == "authentication"


def test_offline_fallback_structured_classification_and_groq_single_attempt(tmp_path, monkeypatch):
    from app.adapters.asr import select_transcriber
    from app.adapters.groq_asr import GroqTranscriber, _GroqError
    from app.adapters.offline_fallback import _should_fall_back_offline

    # 401 whose Request ID happens to contain "502" must NOT trigger offline fallback.
    auth_err = _GroqError("Groq API Key 无效（HTTP：401；Request ID：req_502_abc）", category="authentication", status_code=401)
    assert _should_fall_back_offline(auth_err) == (False, "")

    # HTTP 500 upstream error MUST trigger offline fallback.
    err_500 = _GroqError("Groq ASR 调用失败（HTTP：500）", category="upstream", status_code=500)
    assert _should_fall_back_offline(err_500) == (True, "http_500")

    # select_transcriber wraps SiliconFlow directly in FreeOfflineFallback when offline Whisper is ready,
    # even if asr_shared_fallback_api_key is configured, and wraps Groq with max_attempts=1.
    import app.adapters.paid_asr  # noqa: F401 - ensure real offline_configuration_issue is bound before patch
    monkeypatch.setattr("app.adapters.multi_asr.offline_configuration_issue", lambda s: None)
    sf_cfg = replace(Settings(), asr_provider="siliconflow", siliconflow_api_key="k1", asr_shared_fallback_api_key="k2")
    sf_wrapper = select_transcriber(sf_cfg, False)
    assert isinstance(sf_wrapper, FreeOfflineFallback)

    groq_cfg = replace(Settings(), asr_provider="groq", groq_api_key="gk", groq_free_tier_confirmed=True)
    groq_wrapper = select_transcriber(groq_cfg, False)
    assert isinstance(groq_wrapper, FreeOfflineFallback)
    assert isinstance(groq_wrapper.primary, GroqTranscriber)
    assert groq_wrapper.primary.max_attempts == 1

    # M4 & M6: under shared SiliconFlow key, Groq 401 must NOT trigger SiliconFlow fallback, and max_attempts is 1.
    from app.adapters.asr import SiliconFlowFallback
    shared_groq_cfg = replace(
        Settings(), asr_provider="groq", groq_api_key="gk", groq_free_tier_confirmed=True,
        asr_shared_fallback_api_key="sf-shared",
    )
    fallback_wrapper = select_transcriber(shared_groq_cfg, False)
    assert isinstance(fallback_wrapper, SiliconFlowFallback)
    seen_attempts = []
    sf_called = []

    def fake_groq_transcribe(self, audio_path, task_id, reporter=None):
        seen_attempts.append(self.max_attempts)
        raise _GroqError("Groq API Key 无效（HTTP：401）", category="authentication", status_code=401)

    def fake_sf_transcribe(self, audio_path, task_id, reporter=None):
        sf_called.append(1)
        return []

    monkeypatch.setattr(GroqTranscriber, "transcribe", fake_groq_transcribe)
    monkeypatch.setattr("app.adapters.multi_asr.UnifiedTranscriber.transcribe", fake_sf_transcribe)
    audio = tmp_path / "m4.wav"
    audio.write_bytes(b"fake")
    with pytest.raises(_GroqError):
        fallback_wrapper.transcribe(audio, "t-m4")
    assert seen_attempts == [1]
    assert sf_called == []
