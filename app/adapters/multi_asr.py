"""Explicit providers; paid Qwen and its fallback require separate authorization."""
from __future__ import annotations

from dataclasses import dataclass, replace
import base64
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from time import monotonic
from typing import Protocol

import httpx
from app.adapters.audio import FfmpegAudioPreprocessor
from app.adapters.asr import _best_effort_unlink, _split_wav, _wav_duration
from app.config import Settings
from app.errors import WorkflowError
from app.schemas import TranscriptSegment
from app.task_control import execution_registry

SF_MODEL = "FunAudioLLM/SenseVoiceSmall"
CF_MODEL = "@cf/openai/whisper-large-v3-turbo"
_LOCAL_GATE = threading.BoundedSemaphore(1)


def _run_local_worker(args, *, env, timeout, task_id: str | None = None):
    """Kill the interpreter launcher and its child on timeout, then drain pipes."""
    job = None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        from local_helper.process import ExtendedLimits
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, ctypes.wintypes.HANDLE] if hasattr(ctypes, 'wintypes') else [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            kernel.CloseHandle(job)
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _communicate_local_worker(args, env, timeout, job, kernel if job else None, task_id=task_id)
    finally:
        if job:
            kernel.CloseHandle(job)


def _communicate_local_worker(args, env, timeout, job, kernel, *, task_id: str | None = None):
    with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=os.name != 'nt',
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0) as process:
        if job and not kernel.AssignProcessToJobObject(job, int(process._handle)):
            process.kill()
            raise OSError('Cannot own the offline ASR process tree')
        if task_id:
            execution_registry.register_process(task_id, process)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if job:
                kernel.TerminateJobObject(job, 1)
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.kill()
            process.communicate(timeout=5)
            raise
        finally:
            if task_id:
                execution_registry.unregister_process(task_id, process)
        if task_id:
            execution_registry.raise_if_stopped(task_id)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


class Transcriber(Protocol):
    last_duration: float | None
    def transcribe(self, audio_path: Path | None, task_id: str, reporter: object | None = None) -> list[TranscriptSegment]: ...


class ProviderError(WorkflowError):
    def __init__(self, category: str, message: str, *, status_code: int | None = None):
        self.category = category
        self.status_code = status_code
        super().__init__(f"ASR [{category}] {message}；未自动重传或切换服务商。")


@dataclass(frozen=True)
class Capability:
    id: str
    timestamps: bool
    cloud: bool


CAPABILITIES = {p.id: p for p in [Capability("siliconflow", False, True),
    Capability("siliconflow_qwen", True, True), Capability("cloudflare", True, True), Capability("faster_whisper", True, False), Capability("groq", True, True)]}


def pin_provider(request, settings):
    """Persist the destination before queuing, independently of later defaults."""
    from app.subtitles import is_subtitle_file
    if request.url.startswith("upload://") and is_subtitle_file(request.url.removeprefix("upload://")):
        return request.model_copy(update={"asr_provider": None, "asr_paid_authorized": None,
                                          "asr_fallback_authorized": None})
    from app.asr_settings import effective_settings
    settings = effective_settings(settings, request.client_id)
    if request.asr_provider is None and settings.asr_provider in CAPABILITIES:
        updates = {"asr_provider": settings.asr_provider}
        if "asr_require_timestamps" not in request.model_fields_set:
            updates["asr_require_timestamps"] = CAPABILITIES[settings.asr_provider].timestamps
        request = request.model_copy(update=updates)
    if request.asr_provider == 'siliconflow_qwen':
        return request.model_copy(update={
            'asr_paid_authorized': settings.qwen_asr_authorized and request.asr_paid_authorized is not False,
            'asr_fallback_authorized': settings.qwen_fallback_authorized and request.asr_fallback_authorized is not False,
        })
    return request


def offline_configuration_issue(settings: Settings) -> str | None:
    if not settings.faster_whisper_model_path or not Path(settings.faster_whisper_model_path, "model.bin").is_file():
        return "服务器尚未部署离线 Whisper 模型"
    if importlib.util.find_spec("faster_whisper") is None:
        return "服务器尚未安装 faster-whisper 运行依赖"
    return None


def qwen_sensevoice_key(settings: Settings) -> str | None:
    if not (settings.qwen_asr_authorized and settings.qwen_fallback_authorized and settings.qwen_asr_api_key):
        return None
    return settings.siliconflow_api_key or settings.asr_shared_fallback_api_key or settings.qwen_asr_api_key


def sensevoice_fallback_settings(settings: Settings, key: str) -> Settings:
    return replace(settings, asr_provider="siliconflow", asr_require_timestamps=False,
                   asr_free_only=True, siliconflow_api_key=key, siliconflow_asr_model=SF_MODEL)


def provider_catalog(settings: Settings) -> list[dict]:
    offline_issue = offline_configuration_issue(settings)
    qwen_fallback_available = bool(offline_issue and qwen_sensevoice_key(settings))
    issues = {
        "siliconflow": ("请保存硅基流动 API Key" if not settings.siliconflow_api_key else
                        "免费转写仅支持 SenseVoiceSmall" if settings.siliconflow_asr_model != SF_MODEL else None),
        "siliconflow_qwen": (f"Qwen 时间戳依赖离线 Whisper。{offline_issue}" if offline_issue else
                             "请保存 Qwen3-ASR API Key" if not settings.qwen_asr_api_key else
                             "请勾选 Qwen3-ASR 付费授权并保存" if not settings.qwen_asr_authorized else None),
        "cloudflare": None if settings.cloudflare_api_token and re.fullmatch(r"[a-f0-9]{32}", settings.cloudflare_account_id) else "请保存 Cloudflare Account ID 和 API Token",
        "faster_whisper": offline_issue,
        "groq": ("请保存 Groq API Key" if not settings.groq_api_key else
                 "请确认 Groq 免费计划并保存" if settings.asr_free_only and not settings.groq_free_tier_confirmed else None),
    }
    return [{"id": p.id, "timestamps": p.timestamps, "cloud": p.cloud, "configured": issues[p.id] is None,
             "configuration_issue": issues[p.id],
             "offline_unavailable": bool(offline_issue and p.id in ("faster_whisper", "siliconflow_qwen")),
             "fallback_available": p.id == "siliconflow_qwen" and qwen_fallback_available,
             "free_policy": "explicit_paid" if p.id == 'siliconflow_qwen' else "offline" if not p.cloud else "verified_free_plan" if p.id == "cloudflare" else "free_model" if p.id == "siliconflow" else "operator_free_account",
             "model": 'Qwen/Qwen3-ASR-1.7B' if p.id == 'siliconflow_qwen' else SF_MODEL if p.id == "siliconflow" else CF_MODEL if p.id == "cloudflare" else settings.offline_asr_model if p.id == "faster_whisper" else settings.groq_asr_model}
            for p in CAPABILITIES.values()]


class UnifiedTranscriber:
    def __init__(self, settings: Settings, preprocessor=None):
        self.settings = settings
        self.provider = settings.asr_provider
        self.timestamps = CAPABILITIES[self.provider].timestamps
        self.preprocessor = preprocessor or FfmpegAudioPreprocessor()
        self.last_duration = None
        self.diagnostics = {}

    def _client(self):
        return httpx.Client(timeout=httpx.Timeout(max(1, self.settings.asr_timeout_seconds), connect=10),
                            trust_env=False, follow_redirects=False)

    def _request(self, client, method, url, **kwargs):
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TimeoutException:
            raise ProviderError("timeout", "服务连接或识别超时") from None
        except httpx.RequestError:
            raise ProviderError("network", "无法连接所选 ASR 服务") from None
        if not response.is_success:
            category = {401:"authentication",403:"access",402:"cost_policy",429:"quota",413:"size"}.get(response.status_code,"upstream")
            raise ProviderError(category, f"{self.provider} HTTP {response.status_code}", status_code=response.status_code)
        return response

    def _preflight(self, client):
        if self.provider == "siliconflow":
            if self.settings.siliconflow_asr_model != SF_MODEL:
                raise ProviderError("cost_policy", "严格免费模式仅允许 SenseVoiceSmall，Qwen3-ASR 当前为收费模型")
            if self.settings.asr_require_timestamps:
                raise ProviderError("capability", "SenseVoiceSmall 仅返回纯文本，不能生成真实时间戳；请选择时间戳服务")
            if not self.settings.siliconflow_api_key:
                raise ProviderError("configuration", "未配置 SILICONFLOW_API_KEY")
            response = self._request(client, "GET", "https://www.siliconflow.cn/pricing")
            text = html.unescape(re.sub(r"<[^>]+>", " ", response.text))
            match = re.search(r"FunAudioLLM/SenseVoiceSmall(.{0,400})", text, re.S)
            if not match or "免费" not in match[1] or re.search(r"[¥￥$]\s*\d", match[1].split("免费")[0]):
                raise ProviderError("cost_policy", "无法从官方价格页确认 SenseVoiceSmall 免费，已禁止音频上传")
        elif self.provider == "cloudflare":
            s = self.settings
            if not s.cloudflare_api_token or not re.fullmatch(r"[a-f0-9]{32}", s.cloudflare_account_id):
                raise ProviderError("configuration", "未配置 Cloudflare 账号或 Workers AI 令牌")
            response = self._request(client, "GET", f"https://api.cloudflare.com/client/v4/accounts/{s.cloudflare_account_id}/subscriptions",
                                     headers={"Authorization": f"Bearer {s.cloudflare_api_token}"})
            try:
                plans = response.json()["result"]
                names = [str(p["rate_plan"].get("id", ""))+" "+str(p["rate_plan"].get("name", "")) for p in plans]
            except (ValueError,TypeError,KeyError):
                raise ProviderError("cost_policy", "无法验证 Cloudflare 免费计划") from None
            if any("workers" in n.lower() and "free" not in n.lower() for n in names) or not any("workers" in n.lower() and "free" in n.lower() for n in names):
                raise ProviderError("cost_policy", "仅允许已验证的 Workers Free 计划；付费或未知计划均不上传音频")
        else:
            issue = offline_configuration_issue(self.settings)
            if issue:
                raise ProviderError("configuration", issue)

    def transcribe(self, audio_path, task_id, reporter=None):
        if audio_path is None: raise ProviderError("input", "缺少音频文件")
        wav = Path(audio_path).parent / f"{task_id}-provider-16k.wav"
        chunks = []
        local_slot = False
        deadline = monotonic() + max(1, self.settings.asr_task_timeout_seconds)
        try:
            with self._client() as client:
                self._preflight(client)  # Capability/cost checks happen before any audio upload.
                self.preprocessor.convert_to_wav16k(audio_path, wav)
                self.last_duration = _wav_duration(wav)
                if not self.last_duration: raise ProviderError("input", "音频为空或时长无效")
                chunks = _split_wav(wav, task_id, 60, self.last_duration) if self.last_duration > 60 else [wav]
                if self.provider == "faster_whisper":
                    if reporter and hasattr(reporter, "mark_transcribe_waiting"):
                        reporter.mark_transcribe_waiting(self.last_duration, len(chunks))
                    # Queueing is bounded by the task deadline and cooperative stop checks.
                    while not local_slot:
                        execution_registry.raise_if_stopped(task_id)
                        wait_slice = min(0.5, max(0.0, deadline - monotonic()))
                        if wait_slice <= 0:
                            raise ProviderError("capacity", "等待离线转写名额超时")
                        local_slot = _LOCAL_GATE.acquire(timeout=wait_slice)
                if reporter: reporter.mark_transcribe_started(self.last_duration, len(chunks))
                output = []
                for index, chunk in enumerate(chunks):
                    execution_registry.raise_if_stopped(task_id)
                    remaining = min(self.settings.asr_timeout_seconds, deadline-monotonic())
                    if remaining <= 0: raise ProviderError("timeout", "转写总时限已到")
                    data = self._recognize(client, chunk, remaining, local_slot=local_slot, task_id=task_id)
                    if self.timestamps:
                        from app.adapters.groq_asr import _parse_segments
                        try: segments = _parse_segments(data, _wav_duration(chunk) or 0)
                        except (ValueError,KeyError,TypeError,OverflowError): raise ProviderError("response", "服务返回的时间戳格式无效") from None
                        output.extend(s.model_copy(update={"start":s.start+index*60,"end":s.end+index*60}) for s in segments)
                    else:
                        if not isinstance(data, dict) or not isinstance(data.get("text"), str): raise ProviderError("response", "服务返回的文本格式无效")
                        output.append(TranscriptSegment(text=data["text"].strip()))
                    if reporter: reporter.on_transcribe_chunk(index+1, len(chunks))
                if not output or not any(s.text for s in output): raise ProviderError("empty", "未识别到有效语音")
                if self.provider == "faster_whisper" and self.settings.speaker_model_dir:
                    self._label_speakers(wav, output, deadline, task_id=task_id)
                return output
        finally:
            if local_slot:
                _LOCAL_GATE.release()
            for path in chunks:
                if path != wav: _best_effort_unlink(path)
            _best_effort_unlink(wav)

    def _label_speakers(self, wav, segments, deadline, *, task_id: str | None = None):
        from app.adapters.speaker_worker import assign_turns

        timeout = min(600, deadline - monotonic())
        # Whole-recording clustering keeps labels consistent across ASR chunks.
        # Bound the waveform and clustering memory separately from transcription.
        if timeout < 1 or self.last_duration > 3600:
            self.diagnostics["speaker_diarization"] = "budget_exceeded"
            return
        try:
            worker = _run_local_worker(
                [sys.executable, "-m", "app.adapters.speaker_worker", self.settings.speaker_model_dir, str(wav)],
                env=dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1"),
                timeout=timeout,
                task_id=task_id,
            )
            if worker.returncode:
                self.diagnostics["speaker_diarization"] = "unavailable"
                return
            labeled = [segment.model_copy() for segment in segments]
            assign_turns(labeled, json.loads(worker.stdout))
            for segment, label in zip(segments, labeled):
                segment.speaker = label.speaker
            self.diagnostics["speaker_diarization"] = "completed"
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.TimeoutExpired):
            self.diagnostics["speaker_diarization"] = "unavailable"

    def _recognize(self, client, chunk, timeout, *, local_slot=False, task_id: str | None = None):
        if self.provider == "faster_whisper":
            started = monotonic()
            if not local_slot and not _LOCAL_GATE.acquire(timeout=timeout):
                raise ProviderError("capacity", "离线转写繁忙")
            try:
                timeout -= monotonic() - started
                if timeout <= 0: raise ProviderError("timeout", "离线识别等待超时")
                env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
                           FASTER_WHISPER_DEVICE=self.settings.offline_asr_device,
                           FASTER_WHISPER_CUDA_LIBRARY_PATH=self.settings.offline_asr_cuda_library_path)
                try:
                    result = _run_local_worker([sys.executable, "-m", "app.adapters.whisper_worker", self.settings.faster_whisper_model_path, str(chunk)],
                        env=env, timeout=timeout, task_id=task_id)
                except subprocess.TimeoutExpired: raise ProviderError("timeout", "离线识别超时，子进程已终止") from None
                if result.returncode: raise ProviderError("local_runtime", "离线识别进程失败，请检查模型与内存")
                try:
                    data = json.loads(result.stdout)
                    if isinstance(data, dict) and data.get('device') in ('cpu', 'cuda'):
                        self.diagnostics['asr_devices'] = sorted(set(
                            self.diagnostics.get('asr_devices', []) + [data['device']]))
                    return data
                except ValueError: raise ProviderError("response", "离线结果格式无效") from None
            finally:
                if not local_slot:
                    _LOCAL_GATE.release()
        if self.provider == "siliconflow":
            with chunk.open("rb") as stream:
                r = self._request(client, "POST", "https://api.siliconflow.cn/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {self.settings.siliconflow_api_key}"},
                    data={"model": SF_MODEL}, files={"file": ("audio.wav", stream, "audio/wav")}, timeout=timeout)
        else:
            r = self._request(client, "POST", f"https://api.cloudflare.com/client/v4/accounts/{self.settings.cloudflare_account_id}/ai/run/{CF_MODEL}",
                headers={"Authorization": f"Bearer {self.settings.cloudflare_api_token}"},
                json={"audio": base64.b64encode(chunk.read_bytes()).decode(), "task": "transcribe"}, timeout=timeout)
        try:
            data = r.json()
            if self.provider == "cloudflare":
                if data.get("success") is not True: raise ProviderError("upstream", "Cloudflare 拒绝了识别请求")
                return data["result"]
            return data
        except (ValueError,KeyError,TypeError): raise ProviderError("response", "ASR 返回了无效 JSON") from None
