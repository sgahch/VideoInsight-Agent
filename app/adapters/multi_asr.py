"""Explicit providers; paid Qwen and its fallback require separate authorization."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, replace
import base64
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
from time import monotonic
from typing import Protocol

import httpx
from app.adapters.audio import FfmpegAudioPreprocessor, encode_mp3_16k
from app.adapters.asr import _best_effort_unlink, _split_wav, _wav_duration
from app.config import Settings
from app.errors import WorkflowError
from app.schemas import TranscriptSegment
from app.task_control import execution_registry

SF_MODEL = "FunAudioLLM/SenseVoiceSmall"
CF_MODEL = "@cf/openai/whisper-large-v3-turbo"
_LOCAL_GATE = threading.BoundedSemaphore(1)
_PRICING_LOCK = threading.Lock()
_PRICING_CACHE: dict[str, float] = {}


@contextmanager
def _worker_job():
    job = None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        from local_helper.process import ExtendedLimits
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            kernel.CloseHandle(job)
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield job, kernel if job else None
    finally:
        if job:
            kernel.CloseHandle(job)


def _resume_suspended_worker(kernel, pid):
    """Popen closed hThread. Locate the suspended primary thread by process ID."""
    import ctypes
    from ctypes import wintypes

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for fn in (kernel.Thread32First, kernel.Thread32Next):
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = THREADENTRY32(dwSize=ctypes.sizeof(THREADENTRY32))
        found = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while found and entry.th32OwnerProcessID != pid:
            entry.dwSize = ctypes.sizeof(entry)
            found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        if not found:
            raise OSError('Cannot locate suspended ASR worker thread')
        thread = kernel.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.ResumeThread(thread) != 1:
                raise OSError('Cannot resume suspended ASR worker thread')
        finally:
            kernel.CloseHandle(thread)
    finally:
        kernel.CloseHandle(snapshot)


@contextmanager
def _local_process(args, env, task_id, *, stderr=subprocess.PIPE, read_stdout=None):
    reader = None
    flags = (subprocess.CREATE_NO_WINDOW | 0x00000004) if os.name == 'nt' else 0  # CREATE_SUSPENDED
    with _worker_job() as (job, kernel), subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=stderr,
                          start_new_session=os.name != 'nt', creationflags=flags) as process:
        try:
            if job:
                if not kernel.AssignProcessToJobObject(job, int(process._handle)):
                    raise OSError('Cannot own the offline ASR process tree')
                _resume_suspended_worker(kernel, process.pid)
            if task_id:
                execution_registry.register_process(task_id, process)
            if read_stdout:
                reader = threading.Thread(target=read_stdout, args=(process.stdout,), daemon=True)
                reader.start()
            yield process
        except BaseException:
            if job:
                kernel.TerminateJobObject(job, 1)
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.kill()
            process.wait(timeout=5)
            if task_id:
                execution_registry.raise_if_stopped(task_id)
            raise
        else:
            if job and reader is not None:
                kernel.TerminateJobObject(job, 1)
                process.wait(timeout=5)
        finally:
            if reader is not None:
                if reader.ident is not None:
                    reader.join(timeout=2.0)
                if reader.is_alive():
                    # The reader owns the stream. Keep Popen.__exit__ off its buffer lock.
                    process.stdout = None
                else:
                    try:
                        process.stdout.close()
                    except OSError:
                        pass
            if task_id:
                execution_registry.unregister_process(task_id, process)
        if task_id:
            execution_registry.raise_if_stopped(task_id)


def _run_local_worker(args, *, env, timeout, task_id: str | None = None):
    with _local_process(args, env, task_id) as process:
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


_ORIGINAL_RUN_LOCAL_WORKER = _run_local_worker


def _run_local_whisper_batch(args, *, env, per_chunk_timeout, deadline, expected_chunks,
                             on_chunk, task_id=None):
    """Drain stdout concurrently so a silent worker can still be stopped."""
    lines = queue.Queue()

    def read_lines(stream):
        try:
            for line in stream:
                lines.put(line)
        except (OSError, ValueError):
            if not stream.closed:
                raise
        finally:
            lines.put(None)

    def remaining():
        if task_id:
            execution_registry.raise_if_stopped(task_id)
        seconds = min(deadline, chunk_deadline) - monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(args, per_chunk_timeout)
        return min(0.1, seconds)

    chunk_deadline = monotonic() + per_chunk_timeout
    remaining()
    with _local_process(args, env, task_id, stderr=subprocess.DEVNULL, read_stdout=read_lines) as process:
        received = 0
        while True:
            try:
                line = lines.get(timeout=remaining())
            except queue.Empty:
                continue
            remaining()
            if line is None:
                break
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict) or received >= expected_chunks:
                    raise ValueError
            except ValueError:
                raise ProviderError("response", "离线结果格式无效") from None
            on_chunk(payload)
            received += 1
            chunk_deadline = monotonic() + per_chunk_timeout
        while process.poll() is None:
            timeout = remaining()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                continue
        if process.returncode or received != expected_chunks:
            raise ProviderError("local_runtime", "离线识别进程未完整返回结果")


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
             "plain_text_available": bool(p.id == "siliconflow_qwen" and settings.qwen_asr_api_key
                                          and settings.qwen_asr_authorized),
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
        self._metrics_lock = threading.Lock()
        self._reset_metrics()

    def _reset_metrics(self):
        self.diagnostics = dict(asr_worker_starts=0, asr_queue_seconds=0.0, asr_convert_seconds=0.0,
                                asr_model_load_seconds=0.0, asr_inference_seconds=0.0,
                                asr_preflight_seconds=0.0, asr_cloud_requests=0,
                                asr_cloud_seconds=0.0, asr_rate_limit_count=0)
        self._deadline = None

    @contextmanager
    def _measure(self, name):
        start = monotonic()
        try:
            yield
        finally:
            self.diagnostics[name] += monotonic() - start

    def _remaining(self, deadline):
        remaining = min(self.settings.asr_timeout_seconds, deadline - monotonic())
        if remaining <= 0:
            raise ProviderError("timeout", "转写总时限已到")
        return remaining

    def _client(self):
        return httpx.Client(timeout=httpx.Timeout(max(1, self.settings.asr_timeout_seconds), connect=10),
                            trust_env=False, follow_redirects=False)

    def _request(self, client, method, url, *, abort_event: threading.Event | None = None, **kwargs):
        if self._deadline is not None:
            kwargs["timeout"] = min(kwargs.get("timeout", self.settings.asr_timeout_seconds),
                                    self._remaining(self._deadline))
        if abort_event is not None and abort_event.is_set():
            return None
        if method == "POST":
            with self._metrics_lock:
                if abort_event is not None and abort_event.is_set():
                    return None
                self.diagnostics["asr_cloud_requests"] += 1
        error = None
        try:
            # Keep network I/O concurrent. Undo the reservation if aborted on lock release.
            if abort_event is not None and abort_event.is_set():
                if method == "POST":
                    with self._metrics_lock:
                        self.diagnostics["asr_cloud_requests"] -= 1
                return None
            response = client.request(method, url, **kwargs)
        except httpx.TimeoutException:
            error = ProviderError("timeout", "服务连接或识别超时")
        except (httpx.RequestError, UnicodeError):
            error = ProviderError("network", "无法连接所选 ASR 服务")
        # Raising inside the handler retains the authenticated request in __context__.
        if error is not None:
            del kwargs
            raise error
        if not response.is_success:
            status = response.status_code
            del response, kwargs
            if status == 429:
                with self._metrics_lock:
                    self.diagnostics["asr_rate_limit_count"] += 1
            category = {401:"authentication",403:"access",402:"cost_policy",429:"quota",413:"size"}.get(status,"upstream")
            raise ProviderError(category, f"{self.provider} HTTP {status}", status_code=status)
        return response

    def _verify_free_price(self, client):
        response = self._request(client, "GET", "https://www.siliconflow.cn/pricing")
        body = response.text
        if re.search(r"<div\b[^>]*PricingSection_row", body, flags=re.I):
            # SiliconFlow's pricing grid nests cell <div>s inside each PricingSection_row.
            # Split strictly on row/section boundaries so a model's identifier stays paired
            # with its own sibling billingCell and never crosses into the next model row.
            rows = re.sub(
                r"<div\b[^>]*PricingSection_row[^>]*>|</(?:section|article|tr|li)>",
                "\n",
                body,
                flags=re.I,
            )
        else:
            rows = re.sub(r"</(?:tr|li|div|p|section|article)>|<br\s*/?>", "\n", body, flags=re.I)
        text = html.unescape(re.sub(r"<[^>]+>", " ", rows))
        match = re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(SF_MODEL) + r"(?![A-Za-z0-9_.-])", text)
        window = text[match.end():match.end() + 200] if match else ""
        # A rate like 1/min or CNY/min is not the start of another model.
        model = r"(?<![A-Za-z0-9_.-])(?!(?:\d+(?:\.\d+)?|CNY|RMB|USD)/)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
        entry = re.split(r"[\r\n]|" + model, window, maxsplit=1, flags=re.I)[0]
        excluded = r"[非不无]免费|免费(?:额度|试用)?后|超出免费|收费|付费"
        paid = r"[¥￥$]|\b(?:CNY|RMB|USD)\b|\d+(?:\.\d+)?\s*(?:元|分|/\s*(?:min|分钟|秒|小时|hour|s|m|千|k))"
        if (not re.search(r"(?<![非不无])免费", entry) or re.search(excluded, entry)
                or re.search(paid, entry, re.I)):
            raise ProviderError("cost_policy", "无法从官方价格页确认 SenseVoiceSmall 免费，已禁止音频上传")

    def _preflight(self, client):
        if self.provider == "siliconflow":
            if self.settings.siliconflow_asr_model != SF_MODEL:
                raise ProviderError("cost_policy", "严格免费模式仅允许 SenseVoiceSmall，Qwen3-ASR 当前为收费模型")
            if self.settings.asr_require_timestamps:
                raise ProviderError("capability", "SenseVoiceSmall 仅返回纯文本，不能生成真实时间戳；请选择时间戳服务")
            if not self.settings.siliconflow_api_key:
                raise ProviderError("configuration", "未配置 SILICONFLOW_API_KEY")
            ttl = self.settings.siliconflow_pricing_cache_seconds
            if (ttl <= 0 or "_client" in vars(self)
                    or type(getattr(client, "_transport", None)) is not httpx.HTTPTransport):
                return self._verify_free_price(client)
            with _PRICING_LOCK:
                if monotonic() < _PRICING_CACHE.get(SF_MODEL, 0):
                    return
                _PRICING_CACHE.pop(SF_MODEL, None)
                self._verify_free_price(client)
                _PRICING_CACHE[SF_MODEL] = monotonic() + ttl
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

    def transcribe(self, audio_path, task_id, reporter=None, *, control_task_id: str | None = None,
                   preconverted_wav: Path | None = None, deadline: float | None = None):
        if audio_path is None:
            raise ProviderError("input", "缺少音频文件")
        self._reset_metrics()
        control_id = control_task_id or task_id
        wav = preconverted_wav or Path(audio_path).parent / f"{task_id}-provider-16k.wav"
        chunks = []
        local_slot = False
        if deadline is None:
            deadline = monotonic() + max(1, self.settings.asr_task_timeout_seconds)
        self._deadline = deadline
        try:
            execution_registry.raise_if_stopped(control_id)
            with self._client() as client:
                with self._measure("asr_preflight_seconds"):
                    self._preflight(client)
                if preconverted_wav is None:
                    with self._measure("asr_convert_seconds"):
                        self.preprocessor.convert_to_wav16k(audio_path, wav)
                self.last_duration = _wav_duration(wav)
                if not self.last_duration:
                    raise ProviderError("input", "音频为空或时长无效")
                size = max(30, self.settings.siliconflow_asr_chunk_seconds) if self.provider == "siliconflow" else 60
                chunks = _split_wav(wav, task_id, size, self.last_duration) if self.last_duration > size else [wav]
                if self.provider == "faster_whisper":
                    if reporter and hasattr(reporter, "mark_transcribe_waiting"):
                        reporter.mark_transcribe_waiting(self.last_duration, len(chunks))
                    with self._measure("asr_queue_seconds"):
                        while not local_slot:
                            execution_registry.raise_if_stopped(control_id)
                            wait_slice = min(0.5, deadline - monotonic())
                            if wait_slice <= 0:
                                raise ProviderError("capacity", "等待离线转写名额超时")
                            local_slot = _LOCAL_GATE.acquire(timeout=wait_slice)
                if reporter:
                    reporter.mark_transcribe_started(self.last_duration, len(chunks))
                if local_slot:
                    output = self._transcribe_chunks(client, chunks, control_id, deadline, reporter)
                else:
                    with self._measure("asr_cloud_seconds"):
                        output = self._transcribe_chunks(client, chunks, control_id, deadline, reporter)
                execution_registry.raise_if_stopped(control_id)
                if not output or not any(s.text for s in output):
                    raise ProviderError("empty", "未识别到有效语音")
                if local_slot and self.settings.speaker_model_dir:
                    self._label_speakers(wav, output, deadline, task_id=control_id)
                return output
        finally:
            if local_slot:
                _LOCAL_GATE.release()
            for path in chunks:
                if path != wav:
                    _best_effort_unlink(path)
            if preconverted_wav is None:
                _best_effort_unlink(wav)

    def _transcribe_chunks(self, client, chunks, control_id, deadline, reporter):
        total = len(chunks)
        local = self.provider == "faster_whisper"
        results = [None] * total
        completed = 0

        def recognize(index, failed=None):
            execution_registry.raise_if_stopped(control_id)
            timeout = self._remaining(deadline)
            if failed is not None and failed.is_set():
                return None
            return self._recognize(client, chunks[index], timeout,
                                   local_slot=local, task_id=control_id, failed=failed)

        def accept(index, data):
            nonlocal completed
            execution_registry.raise_if_stopped(control_id)
            if self.timestamps:
                from app.adapters.groq_asr import _parse_segments
                try:
                    segments = _parse_segments(data, _wav_duration(chunks[index]) or 0)
                except (ValueError, KeyError, TypeError, OverflowError):
                    raise ProviderError("response", "服务返回的时间戳格式无效") from None
                results[index] = [s.model_copy(update={"start": s.start + index * 60,
                                                       "end": s.end + index * 60}) for s in segments]
                if local:
                    self._record_worker_metrics(data)
            else:
                if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                    raise ProviderError("response", "服务返回的文本格式无效")
                results[index] = [TranscriptSegment(text=data["text"].strip())]
            completed += 1
            if reporter:
                reporter.on_transcribe_chunk(completed, total)

        if (local and total > 1 and getattr(self._recognize, "__func__", None) is _ORIGINAL_RECOGNIZE
                and _run_local_worker is _ORIGINAL_RUN_LOCAL_WORKER):
            self._remaining(deadline)
            self.diagnostics["asr_worker_starts"] += 1
            manifest = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=chunks[0].parent,
                                                   prefix="whisper-", suffix=".json", delete=False)
            try:
                with manifest:
                    json.dump({"chunks": list(map(str, chunks))}, manifest, ensure_ascii=False)
                args = [sys.executable, "-m", "app.adapters.whisper_worker", "--batch-manifest",
                        self.settings.faster_whisper_model_path, manifest.name]
                _run_local_whisper_batch(args, env=self._whisper_env(), deadline=deadline,
                                         per_chunk_timeout=self.settings.asr_timeout_seconds,
                                         expected_chunks=total, task_id=control_id,
                                         on_chunk=lambda data: accept(completed, data))
            except subprocess.TimeoutExpired:
                raise ProviderError("timeout", "离线识别超时，子进程已终止") from None
            finally:
                _best_effort_unlink(Path(manifest.name))
        elif self.provider == "siliconflow" and total > 1 and self.settings.siliconflow_asr_max_workers > 1:
            self._parallel_chunks(total, recognize, accept, control_id, deadline)
        else:
            for index in range(total):
                accept(index, recognize(index))
        return [segment for group in results for segment in group]

    def _parallel_chunks(self, total, recognize, accept, control_id, deadline):
        # Keep only one request per worker outstanding. No queued upload can
        # start behind a failed request while the main thread handles the error.
        limit = min(total, 4, self.settings.siliconflow_asr_max_workers)
        failed = threading.Event()

        def worker(index):
            try:
                return recognize(index, failed)
            except BaseException:
                failed.set()
                raise

        pending = {}
        index = 0
        with ThreadPoolExecutor(max_workers=limit) as pool:
            try:
                while not failed.is_set() and (pending or index < total):
                    execution_registry.raise_if_stopped(control_id)
                    timeout = min(0.1, self._remaining(deadline))
                    while index < total and len(pending) < limit:
                        if failed.is_set():
                            break
                        pending[pool.submit(worker, index)] = index
                        index += 1
                    done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                    for future in done:
                        if failed.is_set():
                            break
                        accept(pending.pop(future), future.result())
            finally:
                failed.set()
                for future in pending:
                    future.cancel()
        # The failing future may not have been in the coordinator's last snapshot.
        for future in pending:
            if not future.cancelled():
                future.result()

    def _whisper_env(self):
        s = self.settings
        cpu_count = os.cpu_count() or 1
        auto_threads = min(6, max(1, cpu_count - 2)) if cpu_count >= 6 else min(4, max(1, cpu_count))
        threads = str(s.offline_asr_cpu_threads if s.offline_asr_cpu_threads > 0 else auto_threads)
        return dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OMP_NUM_THREADS=threads,
                    OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS=threads,
                    FASTER_WHISPER_DEVICE=s.offline_asr_device,
                    FASTER_WHISPER_CUDA_LIBRARY_PATH=s.offline_asr_cuda_library_path,
                    FASTER_WHISPER_CPU_THREADS=threads,
                    FASTER_WHISPER_BEAM_SIZE=str(s.offline_asr_beam_size),
                    FASTER_WHISPER_BEST_OF=str(s.offline_asr_best_of),
                    FASTER_WHISPER_TEMPERATURE=str(s.offline_asr_temperature),
                    FASTER_WHISPER_VAD_FILTER=str(int(s.offline_asr_vad_filter)),
                    FASTER_WHISPER_LANGUAGE=s.offline_asr_language)

    def _prepare_cloud_upload(self, chunk: Path, timeout: float) -> tuple[Path, str, str, bool]:
        if (
            self.settings.siliconflow_asr_upload_format == "mp3"
            and chunk.suffix.lower() == ".wav"
            and chunk.is_file()
            and chunk.stat().st_size >= 65536
        ):
            mp3_path = chunk.with_suffix(".mp3")
            encoded = encode_mp3_16k(
                chunk,
                mp3_path,
                bitrate=self.settings.siliconflow_asr_mp3_bitrate,
                timeout_seconds=min(60.0, timeout),
            )
            if encoded is not None and encoded.stat().st_size < chunk.stat().st_size:
                return encoded, "audio.mp3", "audio/mpeg", True
            _best_effort_unlink(mp3_path)
        return chunk, "audio.wav", "audio/wav", False

    def _record_worker_metrics(self, data):
        if data.get("device") in ("cpu", "cuda"):
            devices = self.diagnostics.get("asr_devices", [])
            self.diagnostics["asr_devices"] = sorted(set(devices + [data["device"]]))
        for field in ("model_load_seconds", "inference_seconds"):
            value = data.get(field)
            if isinstance(value, (float, int)) and math.isfinite(value) and value >= 0:
                self.diagnostics["asr_" + field] += value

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

    def _recognize(self, client, chunk, timeout, *, local_slot=False, task_id: str | None = None, failed=None):
        if self.provider == "faster_whisper":
            started = monotonic()
            if not local_slot and not _LOCAL_GATE.acquire(timeout=timeout):
                raise ProviderError("capacity", "离线转写繁忙")
            try:
                timeout -= monotonic() - started
                if timeout <= 0: raise ProviderError("timeout", "离线识别等待超时")
                env = self._whisper_env()
                self.diagnostics["asr_worker_starts"] += 1
                try:
                    result = _run_local_worker([sys.executable, "-m", "app.adapters.whisper_worker", self.settings.faster_whisper_model_path, str(chunk)],
                        env=env, timeout=timeout, task_id=task_id)
                except subprocess.TimeoutExpired: raise ProviderError("timeout", "离线识别超时，子进程已终止") from None
                if result.returncode: raise ProviderError("local_runtime", "离线识别进程失败，请检查模型与内存")
                try:
                    return json.loads(result.stdout)
                except ValueError: raise ProviderError("response", "离线结果格式无效") from None
            finally:
                if not local_slot:
                    _LOCAL_GATE.release()
        if self.provider == "siliconflow":
            upload_path, filename, content_type, cleanup = self._prepare_cloud_upload(chunk, timeout)
            try:
                with upload_path.open("rb") as stream:
                    if failed is not None and failed.is_set():
                        return None
                    r = self._request(client, "POST", "https://api.siliconflow.cn/v1/audio/transcriptions",
                        abort_event=failed,
                        headers={"Authorization": f"Bearer {self.settings.siliconflow_api_key}"},
                        data={"model": SF_MODEL}, files={"file": (filename, stream, content_type)}, timeout=timeout)
                    if r is None:
                        return None
            finally:
                if cleanup:
                    _best_effort_unlink(upload_path)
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
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ProviderError("response", "ASR 返回了无效 JSON") from None


_ORIGINAL_RECOGNIZE = UnifiedTranscriber._recognize
