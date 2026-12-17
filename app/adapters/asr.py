from __future__ import annotations

import logging
import struct
import subprocess
import threading
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING

from app.adapters.audio import (
    FfmpegAudioPreprocessor,
    audio_duration,
    resolve_ffmpeg,
)
from app.config import Settings
from app.errors import ExternalDependencyError, VideoInsightError, WorkflowError
from app.schemas import TranscriptSegment

if TYPE_CHECKING:
    from app.adapters.groq_asr import GroqTranscriber


LOGGER = logging.getLogger(__name__)
_ASR_GATES: dict[int, threading.BoundedSemaphore] = {}
_ASR_GATES_LOCK = threading.Lock()


def _recognition_gate(limit: int) -> threading.BoundedSemaphore:
    with _ASR_GATES_LOCK:
        if limit not in _ASR_GATES:
            _ASR_GATES[limit] = threading.BoundedSemaphore(limit)
        return _ASR_GATES[limit]


class _RecognitionError(WorkflowError):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


def _recognition_error(result: object, settings: Settings) -> _RecognitionError:
    code = str(getattr(result, "code", "") or "")
    message = str(getattr(result, "message", "") or "服务未返回错误详情")
    status = getattr(result, "status_code", None)
    lower_code = code.casefold()
    lower_message = message.casefold()
    retryable = status in (408, 429, 500, 502, 503, 504)

    if lower_code == "arrearage" or "account is in good standing" in lower_message:
        detail = (
            "ASR 账号计费状态异常。请检查 DASHSCOPE_API_KEY 所属阿里云账号的欠费和余额状态；"
            "若账务正常，请确认 Key 所属账号或联系阿里云支持。"
        )
        retryable = False
    elif lower_code == "accessdenied.unpurchased" or "access to model denied" in lower_message:
        detail = (
            "ASR 模型访问被拒绝。请用 DASHSCOPE_API_KEY 所属主账号检查是否已开通阿里云百炼服务，"
            "并核对模型调用权限、地域和业务空间。修改 AI 总结模型配置不会改变 ASR 权限。"
        )
        retryable = False
    elif status == 401 or lower_code in ("invalidapikey", "invalid_api_key"):
        detail = "ASR API Key 鉴权失败。请检查 DASHSCOPE_API_KEY 是否有效，以及 Key 与服务地域是否匹配。"
        retryable = False
    elif status == 403 or lower_code in ("model.accessdenied", "workspace.accessdenied", "accessdenied"):
        detail = "ASR 调用权限不足。请检查 DASHSCOPE_API_KEY 所属账号的模型权限、业务空间和服务开通状态。"
        retryable = False
    else:
        detail = f"ASR 识别失败：{message}"

    context = [f"模型：{settings.dashscope_asr_model}"]
    if status is not None:
        context.append(f"HTTP：{status}")
    if code:
        context.append(f"错误码：{code}")
    request_id = getattr(result, "request_id", None)
    if request_id:
        context.append(f"Request ID：{request_id}")
    text = f"{detail}（{'；'.join(context)}）"
    if settings.dashscope_api_key:
        text = text.replace(settings.dashscope_api_key, "[REDACTED]")
    return _RecognitionError(text, retryable=retryable)


class MockTranscriber:
    def __init__(self) -> None:
        # 与 MockDownloader 返回的时长保持一致，便于量化演示。
        self.last_duration: float | None = 180.0

    def transcribe(
        self,
        audio_path: Path | None,
        task_id: str,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        return [
            TranscriptSegment(start=0, end=18, text="大家好，今天分享一次 AI 产品经理岗位的面试经验。"),
            TranscriptSegment(start=18, end=56, text="面试官先问了项目背景，我介绍了视频分析助手从链接解析、语音转写到结构化总结的流程。"),
            TranscriptSegment(start=56, end=104, text="随后被问到如何控制模型幻觉，我回答会把事实核查拆成声明抽取、联网搜索、证据比对和风险标注四步。"),
            TranscriptSegment(start=104, end=146, text="最后讨论了合规问题，包括用户授权、原始音视频自动删除和敏感内容审核。"),
            TranscriptSegment(start=146, end=180, text="我的复盘建议是先做最小闭环，用真实样本验证下载成功率、转写质量和总结可用性。"),
        ]


def select_transcriber(
    settings: Settings, use_mock: bool,
):
    if use_mock:
        return MockTranscriber()
    provider = settings.asr_provider.strip().lower()
    if provider == "siliconflow_qwen" and not settings.asr_require_timestamps:
        # This adapter already falls back per chunk. A whole-file retry could
        # upload successful chunks again or start an unwanted Whisper worker.
        return _configured_transcriber(settings)
    qwen_can_fall_back = provider == "siliconflow_qwen" and settings.qwen_fallback_authorized
    from app.adapters.multi_asr import offline_configuration_issue
    offline_ready = offline_configuration_issue(settings) is None
    if provider == "siliconflow" and offline_ready:
        from app.adapters.offline_fallback import FreeOfflineFallback
        return FreeOfflineFallback(_configured_transcriber(settings), settings)
    if settings.asr_shared_fallback_api_key or qwen_can_fall_back:
        return SiliconFlowFallback(settings)
    if provider in ("cloudflare", "groq") and offline_ready:
        from app.adapters.offline_fallback import FreeOfflineFallback
        adapter = _configured_transcriber(settings, groq_max_attempts=1)
        return FreeOfflineFallback(adapter, settings)
    return _configured_transcriber(settings)


def _configured_transcriber(settings: Settings, *, groq_max_attempts: int = 3):
    provider = settings.asr_provider.strip().lower()
    if provider == 'siliconflow_qwen':
        from app.adapters.paid_asr import PaidQwenTranscriber
        return PaidQwenTranscriber(settings)
    if settings.asr_free_only and (provider == "paraformer" or (provider == "groq" and not settings.groq_free_tier_confirmed)):
        raise ExternalDependencyError("严格免费模式禁止收费 ASR 或未确认免费计划的 Groq；请选择离线 Whisper 或已验证免费服务。")
    if provider == "paraformer":
        return ParaformerTranscriber(settings)
    if provider == "groq":
        from app.adapters.groq_asr import GroqTranscriber

        return GroqTranscriber(settings, max_attempts=groq_max_attempts)
    if provider in ("siliconflow", "cloudflare", "faster_whisper"):
        from app.adapters.multi_asr import UnifiedTranscriber
        return UnifiedTranscriber(settings)
    raise ExternalDependencyError("ASR_PROVIDER 配置无效，仅支持 paraformer 或 groq。")


class SiliconFlowFallback:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.last_duration: float | None = None
        self.timestamps = True
        self.diagnostics: dict = {}

    def transcribe(self, audio_path: Path | None, task_id: str, reporter: object | None = None) -> list[TranscriptSegment]:
        try:
            adapter = _configured_transcriber(self.settings, groq_max_attempts=1)
            segments = adapter.transcribe(audio_path, task_id, reporter=reporter)
        except VideoInsightError as error:
            from app.adapters.multi_asr import SF_MODEL, qwen_sensevoice_key, sensevoice_fallback_settings
            from app.adapters.paid_asr import OfflineWhisperUnavailable

            if audio_path is None or getattr(error, "category", None) == "input":
                raise
            same_provider_shared = self.settings.asr_provider.strip().lower() == "siliconflow"
            if (
                not same_provider_shared
                and not isinstance(error, OfflineWhisperUnavailable)
                and getattr(error, "category", None) in (
                    "authentication", "access", "configuration", "cost_policy", "capability", "size",
                )
            ):
                raise
            if self.settings.asr_authorization_check and not self.settings.asr_authorization_check()[1]:
                raise

            fallback_key = self.settings.asr_shared_fallback_api_key
            reason = getattr(error, "category", type(error).__name__)
            if isinstance(error, OfflineWhisperUnavailable):
                fallback_key = qwen_sensevoice_key(self.settings)
                reason = "offline_whisper_unavailable"
            if not fallback_key:
                raise

            adapter = _configured_transcriber(sensevoice_fallback_settings(self.settings, fallback_key))
            try:
                segments = adapter.transcribe(audio_path, task_id, reporter=reporter)
            except VideoInsightError as fallback_error:
                from app.adapters.multi_asr import offline_configuration_issue
                from app.adapters.offline_fallback import _should_fall_back_offline, run_offline_whisper

                eligible, offline_reason = _should_fall_back_offline(fallback_error)
                if eligible and offline_configuration_issue(self.settings) is None:
                    segments, duration, diag = run_offline_whisper(
                        self.settings, audio_path, task_id,
                        reason=offline_reason, primary_provider=self.settings.asr_provider, reporter=reporter,
                    )
                    self.last_duration = duration
                    self.timestamps = True
                    self.diagnostics.update(diag)
                    return segments
                category = getattr(fallback_error, "category", type(fallback_error).__name__)
                raise WorkflowError(f"所选转写服务和硅基流动免费转写均失败（兜底错误：{category}）。") from None
            self.diagnostics.update(
                asr_requested_provider=self.settings.asr_provider, asr_provider="siliconflow",
                asr_model=SF_MODEL, asr_fallback_provider="siliconflow",
                asr_fallback_reason=reason,
            )
        self.last_duration = adapter.last_duration
        self.timestamps = getattr(adapter, "timestamps", True)
        self.diagnostics.update(getattr(adapter, "diagnostics", {}))
        return segments


class ParaformerTranscriber:
    def __init__(self, settings: Settings, preprocessor: FfmpegAudioPreprocessor | None = None) -> None:
        self.settings = settings
        self.preprocessor = preprocessor or FfmpegAudioPreprocessor()
        # 最近一次转写实测到的音频时长（秒）；供 workflow 记录「视频总时长」。
        self.last_duration: float | None = None
        # 当前转写任务 id（供分片进度回调回传，避免层层透传参数）。
        self._current_task_id: str | None = None
        self._terminal_error: _RecognitionError | None = None
        self._terminal_error_lock = threading.Lock()

    def transcribe(
        self,
        audio_path: Path | None,
        task_id: str,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        if audio_path is None:
            raise WorkflowError("ASR 需要音频文件，但下载模块未返回音频路径。")
        if not self.settings.dashscope_api_key:
            raise ExternalDependencyError("未配置 DASHSCOPE_API_KEY，无法调用 Paraformer ASR。")

        with self._terminal_error_lock:
            self._terminal_error = None

        try:
            import dashscope
            from dashscope.audio.asr import Recognition
        except ImportError as exc:
            raise ExternalDependencyError("未安装 dashscope SDK，请安装：pip install -r requirements-asr.txt") from exc

        dashscope.api_key = self.settings.dashscope_api_key
        if self.settings.dashscope_workspace_id:
            dashscope.base_websocket_api_url = (
                f"wss://{self.settings.dashscope_workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
            )

        chunk_seconds = max(1, self.settings.dashscope_asr_chunk_seconds)
        threshold = max(1, self.settings.dashscope_asr_chunk_threshold_seconds)
        max_workers = max(1, self.settings.dashscope_asr_max_workers)

        # 优先用 ffprobe 直接拿时长，决定要不要走长音频分片。没有 ffprobe 时
        # 拿不到时长，统一回退到「整文件转码后测量」的旧路径，行为与原实现一致。
        duration = audio_duration(audio_path)
        self.last_duration = duration

        if duration is None:
            return self._transcribe_legacy(audio_path, task_id, Recognition, reporter)

        if duration >= threshold and chunk_seconds > 0 and max_workers > 1:
            if reporter is not None:
                reporter.mark_transcribe_started(
                    duration,
                    max(1, (int(duration) + chunk_seconds - 1) // chunk_seconds),
                )
            # 快路径：ffmpeg 边解码边把分片送去识别，使「解码」与「上传+识别」
            # 并发进行（之前是整段切完再统一识别，解码时间是纯串行浪费）。
            try:
                return self._transcribe_concurrent(
                    audio_path, task_id, Recognition, chunk_seconds, reporter
                )
            except _RecognitionError:
                # 转码无法修复云端鉴权、计费或服务错误，避免再次上传整段音频。
                raise
            except WorkflowError as exc:
                LOGGER.warning("ffmpeg 并发分片识别失败，回退整文件转码方案：%s", exc)
                return self._transcribe_legacy(audio_path, task_id, Recognition, reporter)

        # 短音频：整文件转码后单次识别（无分片，进度直接标记 1/1）。
        if reporter is not None:
            reporter.mark_transcribe_started(duration, 1)
        wav_path = audio_path.parent / f"{task_id}-16k.wav"
        self.preprocessor.convert_to_wav16k(audio_path, wav_path)
        try:
            segments = self._recognize_file(wav_path, Recognition)
        finally:
            _best_effort_unlink(wav_path)
        if reporter is not None:
            reporter.on_transcribe_chunk(1, 1)
        return segments

    def _recognize_file(self, wav_path: Path, recognition_class: object) -> list[TranscriptSegment]:
        last_error: _RecognitionError | None = None
        # 并发调高后可能撞 DashScope 限流（429/503），退避后重试，避免整段转写白做。
        for attempt in range(3):
            with _recognition_gate(max(1, self.settings.dashscope_asr_global_workers)):
                with self._terminal_error_lock:
                    if self._terminal_error is not None:
                        raise self._terminal_error
                recognition = recognition_class(
                    model=self.settings.dashscope_asr_model,
                    format="wav",
                    sample_rate=16000,
                    language_hints=["zh", "en"],
                    callback=None,
                )
                result = recognition.call(str(wav_path))
                if result.status_code == HTTPStatus.OK:
                    return _result_to_segments(result)
                last_error = _recognition_error(result, self.settings)
                if not last_error.retryable:
                    # 同一视频的其余分片共享终止原因；已在途请求结束后不再发起新调用。
                    with self._terminal_error_lock:
                        if self._terminal_error is None:
                            self._terminal_error = last_error
                        raise self._terminal_error
            if attempt < 2:
                sleep(1.0 * (attempt + 1))
        assert last_error is not None
        raise last_error

    def _recognize_chunk(
        self,
        index: int,
        path: Path,
        chunk_seconds: int,
        recognition_class: object,
    ) -> tuple[int, list[TranscriptSegment]]:
        local_segments = self._recognize_file(path, recognition_class)
        offset = index * chunk_seconds
        return index, [
            segment.model_copy(
                update={"start": segment.start + offset, "end": segment.end + offset}
            )
            for segment in local_segments
        ]

    def _transcribe_concurrent(
        self,
        audio_path: Path,
        task_id: str,
        recognition_class: object,
        chunk_seconds: int,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        """ffmpeg 把源音频解码成 raw PCM 流，主线程边读边按 chunk_seconds 写分片
        WAV 并立即提交识别线程——解码（子进程）与上传+识别（线程池）真正重叠，
        消除「先整段切完再统一识别」的串行等待。分片仍落盘是为了兼容 DashScope
        文件接口（非流式）。
        """
        ffmpeg = resolve_ffmpeg()
        cmd = [ffmpeg, "-i", str(audio_path), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
        stderr_chunks: list[bytes] = []

        def _drain_stderr() -> None:
            try:
                while chunk := proc.stderr.read(4096):
                    stderr_chunks.append(chunk)
            except OSError:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise WorkflowError(f"ffmpeg 启动失败：{exc}") from exc

        executor = None
        chunk_paths: list[Path] = []
        futures = []
        results: list[tuple[int, list[TranscriptSegment]]] = []
        pipeline_error: WorkflowError | None = None
        try:
            with proc:
                try:
                    stderr_thread.start()
                    workers = max(1, self.settings.dashscope_asr_max_workers)
                    executor = ThreadPoolExecutor(max_workers=workers)
                    chunk_bytes = chunk_seconds * 16000 * 2
                    index = 0
                    while data := proc.stdout.read(chunk_bytes):
                        chunk_path = audio_path.parent / f"{task_id}-asr-{index:04d}.wav"
                        chunk_paths.append(chunk_path)
                        _write_wav16k(chunk_path, data)
                        futures.append(
                            executor.submit(self._recognize_chunk, index, chunk_path, chunk_seconds, recognition_class)
                        )
                        index += 1
                    returncode = proc.wait(timeout=5)
                except OSError as exc:
                    raise WorkflowError(f"ffmpeg 分片读写失败：{exc}") from exc
                except subprocess.TimeoutExpired as exc:
                    raise WorkflowError("ffmpeg 输出结束后未正常退出，已中止。") from exc
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    if stderr_thread.ident is not None:
                        stderr_thread.join()

            if returncode != 0:
                detail = b"".join(stderr_chunks).decode("utf-8", "replace").strip() or f"退出码 {returncode}"
                raise WorkflowError(f"ffmpeg 解码失败：{detail}")

            total = (
                (int(self.last_duration) + chunk_seconds - 1) // chunk_seconds
                if self.last_duration
                else max(1, len(futures))
            )
            for done, future in enumerate(as_completed(futures), start=1):
                results.append(future.result())
                if reporter is not None:
                    reporter.on_transcribe_chunk(done, total)
        except _RecognitionError:
            raise
        except WorkflowError as exc:
            pipeline_error = exc
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
            for chunk_path in chunk_paths:
                _best_effort_unlink(chunk_path)

        if pipeline_error is not None:
            # 解码和识别可同时失败。已失败的识别请求不应借整文件转码再上传。
            for future in futures:
                if not future.cancelled() and isinstance(error := future.exception(), _RecognitionError):
                    raise error from pipeline_error
            raise pipeline_error

        segments = [segment for _, chunk in sorted(results) for segment in chunk]
        segments.sort(key=lambda segment: (segment.start, segment.end))
        return segments

    def _transcribe_chunks(
        self,
        chunk_paths: list[Path],
        chunk_seconds: int,
        recognition_class: object,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        workers = min(max(1, self.settings.dashscope_asr_max_workers), len(chunk_paths))

        def recognize_chunk(item: tuple[int, Path]) -> tuple[int, list[TranscriptSegment]]:
            index, path = item
            return self._recognize_chunk(index, path, chunk_seconds, recognition_class)

        results: list[tuple[int, list[TranscriptSegment]]] = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(recognize_chunk, item) for item in enumerate(chunk_paths)]
            done = 0
            total = max(1, len(futures))
            try:
                for future in as_completed(futures):
                    results.append(future.result())
                    done += 1
                    if reporter is not None:
                        reporter.on_transcribe_chunk(done, total)
            finally:
                for future in futures:
                    future.cancel()

        segments = [segment for _, chunk in sorted(results) for segment in chunk]
        segments.sort(key=lambda segment: (segment.start, segment.end))
        return segments

    def _transcribe_legacy(
        self,
        audio_path: Path,
        task_id: str,
        recognition_class: object,
        reporter: object | None = None,
    ) -> list[TranscriptSegment]:
        """旧路径：整文件转 16k WAV → 测时长 → 长则切分并行识别。

        作为「无 ffprobe」或「ffmpeg 分片失败」的兜底，行为与原实现完全一致。
        """
        self._current_task_id = task_id
        wav_path = audio_path.parent / f"{task_id}-16k.wav"
        try:
            self.preprocessor.convert_to_wav16k(audio_path, wav_path)
            duration = _wav_duration(wav_path) or 0.0
            self.last_duration = duration
            chunk_seconds = max(1, self.settings.dashscope_asr_chunk_seconds)
            threshold = max(1, self.settings.dashscope_asr_chunk_threshold_seconds)
            max_workers = max(1, self.settings.dashscope_asr_max_workers)
            if duration >= threshold and chunk_seconds > 0 and max_workers > 1:
                chunk_paths = _split_wav(wav_path, task_id, chunk_seconds, duration)
                try:
                    if reporter is not None:
                        reporter.mark_transcribe_started(duration, max(1, len(chunk_paths)))
                    return self._transcribe_chunks(chunk_paths, chunk_seconds, recognition_class, reporter)
                finally:
                    for chunk_path in chunk_paths:
                        _best_effort_unlink(chunk_path)
            if reporter is not None:
                reporter.mark_transcribe_started(duration, 1)
            segments = self._recognize_file(wav_path, recognition_class)
            if reporter is not None:
                reporter.on_transcribe_chunk(1, 1)
            return segments
        finally:
            _best_effort_unlink(wav_path)


def _best_effort_unlink(path: Path) -> None:
    """删除临时文件，失败只记日志不抛出。

    用 BaseException 是刻意的：某些运行环境（沙箱/内嵌解释器）会把 unlink
    拦截成 SystemExit，那不属于 Exception，若用 except Exception 仍会击穿
    finally 并让整个任务前功尽弃。
    """
    try:
        path.unlink(missing_ok=True)
    except BaseException as exc:  # noqa: BLE001 - 清理路径，吞掉一切错误
        LOGGER.warning("临时文件删除失败，已忽略：%s（%s）", path, exc)


def _result_to_segments(result: object) -> list[TranscriptSegment]:
    segments: list[TranscriptSegment] = []
    for sentence in result.get_sentence() or []:  # type: ignore[attr-defined]
        segments.append(
            TranscriptSegment(
                speaker=str(sentence["speaker_id"]) if sentence.get("speaker_id") is not None else None,
                start=(sentence.get("begin_time") or 0) / 1000,
                end=(sentence.get("end_time") or 0) / 1000,
                text=sentence.get("text", ""),
            )
        )
    return segments


def _wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wav_file:
            rate = wav_file.getframerate()
            return wav_file.getnframes() / rate if rate else None
    except (OSError, wave.Error):
        return None


def _split_wav(path: Path, task_id: str, chunk_seconds: int, duration: float) -> list[Path]:
    del duration  # The frame count is the authoritative boundary for WAV files.
    chunks: list[Path] = []
    try:
        with wave.open(str(path), "rb") as source:
            params = source.getparams()
            frames_per_chunk = max(1, int(params.framerate * chunk_seconds))
            while frames := source.readframes(frames_per_chunk):
                chunk_path = path.parent / f"{task_id}-asr-{len(chunks):04d}.wav"
                chunks.append(chunk_path)
                with wave.open(str(chunk_path), "wb") as target:
                    target.setparams(params)
                    target.writeframes(frames)
    except BaseException:
        for chunk_path in chunks:
            _best_effort_unlink(chunk_path)
        raise
    return chunks


def _write_wav16k(path: Path, pcm: bytes) -> None:
    """把一段 16kHz 单声道 16-bit PCM 字节写成标准 WAV 文件。

    流水线分片直接来自 ffmpeg 的 raw PCM 输出，需要自带 RIFF 头才能被
    DashScope 文件接口当 wav 读取。
    """
    size = len(pcm)
    with open(path, "wb") as handle:
        handle.write(b"RIFF")
        handle.write(struct.pack("<I", 36 + size))
        handle.write(b"WAVE")
        handle.write(b"fmt ")
        # PCM=1, 单声道, 采样率 16000, 字节率 32000, 块对齐 2, 位深 16
        handle.write(struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16))
        handle.write(b"data")
        handle.write(struct.pack("<I", size))
        handle.write(pcm)


def format_transcript(segments: list[TranscriptSegment], include_timestamps: bool = True) -> str:
    def spoken(item: TranscriptSegment) -> str:
        if item.speaker and not item.text.startswith((item.speaker + ": ", item.speaker + "：")):
            return f"{item.speaker}：{item.text}"
        return item.text

    if include_timestamps:
        return "\n".join(f"[{item.start:.2f}-{item.end:.2f}] {spoken(item)}" for item in segments)
    return "".join(spoken(item) for item in segments)
