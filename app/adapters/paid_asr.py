"""Opt-in Qwen text on cloud chunks or real offline speech intervals."""
from dataclasses import replace
import inspect
import math
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
import wave

from app.adapters.asr import _best_effort_unlink, _split_wav, _wav_duration
from app.adapters.multi_asr import (
    SF_MODEL, ProviderError, UnifiedTranscriber, offline_configuration_issue,
    qwen_sensevoice_key, sensevoice_fallback_settings,
)
from app.schemas import TranscriptSegment
from app.task_control import execution_registry

QWEN_MODEL = 'Qwen/Qwen3-ASR-1.7B'


class OfflineWhisperUnavailable(ProviderError):
    def __init__(self, issue: str):
        super().__init__('configuration', f'Qwen 时间戳依赖离线 Whisper。{issue}')


class PaidQwenTranscriber(UnifiedTranscriber):
    def __init__(self, settings, preprocessor=None):
        super().__init__(settings, preprocessor)
        self.local = UnifiedTranscriber(replace(settings, asr_provider='faster_whisper', asr_require_timestamps=True), preprocessor)
        self.timestamps = bool(settings.asr_require_timestamps)

    def check_config(self):
        if not self.settings.qwen_asr_authorized:
            raise ProviderError('cost_policy', '付费 Qwen ASR 尚未获得本账号授权')
        if not self.settings.qwen_asr_api_key:
            raise ProviderError('configuration', '未配置本账号的 Qwen ASR Key')
        if self.timestamps:
            issue = offline_configuration_issue(self.settings)
            if issue:
                raise OfflineWhisperUnavailable(issue)

    def _authorization(self):
        if self.settings.asr_authorization_check:
            return self.settings.asr_authorization_check()
        return self.settings.qwen_asr_authorized, self.settings.qwen_fallback_authorized

    def _result(self, segments, paid, reason):
        total = len(segments)
        fallback = total - paid
        backup = 'faster_whisper' if self.timestamps else 'siliconflow'
        primary = bool(paid or (not self.timestamps and not fallback))
        self.diagnostics.update(
            asr_provider='siliconflow_qwen' if primary else backup,
            asr_model=QWEN_MODEL if primary else (self.local.settings.asr_model if self.timestamps else SF_MODEL),
            asr_requested_provider='siliconflow_qwen',
            asr_timestamp_source='faster_whisper_segments' if self.timestamps else None,
            asr_timestamp_devices=self.local.diagnostics.get('asr_devices', []) if self.timestamps else [],
            asr_total_segments=total, asr_paid_segments=paid, asr_fallback_segments=fallback,
            asr_fallback_reason=reason, asr_fallback_provider=backup if fallback else None,
            asr_mixed_fallback=bool(paid and fallback),
            asr_fallback_ratio=round(fallback / total, 4) if total else 0.0,
        )
        return segments

    def _convert(self, source, target, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ProviderError('timeout', '音频转码总时限已到')
        with self._measure('asr_convert_seconds'):
            return self.preprocessor.convert_to_wav16k(source, target, timeout_seconds=remaining)

    def _require_fallback(self):
        if not self.settings.qwen_fallback_authorized or not self._authorization()[1]:
            raise ProviderError('cost_policy', '本账号已撤销自动兜底授权')

    def _upload(self, client, path, task_id, deadline, *, free_key=None, abort_event=None):
        if free_key is None:
            while (delay := self._next_upload - monotonic()) > 0:
                execution_registry.raise_if_stopped(task_id)
                sleep(min(0.1, delay, self._remaining(deadline)))
            model, key = QWEN_MODEL, self.settings.qwen_asr_api_key
        else:
            model, key = SF_MODEL, free_key
        if abort_event is not None and abort_event.is_set():
            return None
        timeout = self._remaining(deadline)
        upload_path, filename, content_type, cleanup = (
            self._prepare_cloud_upload(path, timeout) if not self.timestamps else (path, 'audio.wav', 'audio/wav', False)
        )
        try:
            with upload_path.open('rb') as stream:
                timeout = self._remaining(deadline)
                if free_key is None:
                    self._next_upload = monotonic() + max(0, self.settings.qwen_asr_min_interval_seconds)
                execution_registry.raise_if_stopped(task_id)
                if abort_event is not None and abort_event.is_set():
                    return None
                if free_key is None:
                    if not self._authorization()[0]:
                        raise ProviderError('cost_policy', '本账号已撤销付费授权，已停止后续上传')
                else:
                    self._require_fallback()
                response = self._request(
                    client, 'POST', 'https://api.siliconflow.cn/v1/audio/transcriptions',
                    abort_event=abort_event,
                    headers={'Authorization': 'Bearer ' + key}, data={'model': model},
                    files={'file': (filename, stream, content_type)}, timeout=timeout)
                if response is None:
                    return None
        finally:
            if cleanup:
                _best_effort_unlink(upload_path)
        try:
            value = response.json().get('text')
        except (ValueError, AttributeError):
            raise ProviderError('response', '转写服务返回格式无效') from None
        if not isinstance(value, str) or not value.strip():
            raise ProviderError('empty', '转写服务未返回有效文本')
        return value.strip()

    def transcribe(self, audio_path, task_id, reporter=None):
        self._reset_metrics()
        self.diagnostics['asr_timeline_seconds'] = 0.0
        self._result([], 0, None)
        self.check_config()
        if audio_path is None:
            raise ProviderError('input', '缺少音频文件')
        execution_registry.raise_if_stopped(task_id)
        self._next_upload = 0.0
        self._deadline = deadline = monotonic() + max(1, self.settings.asr_task_timeout_seconds)
        wav = Path(audio_path).parent / (task_id + '-qwen-16k.wav')
        try:
            if not self.timestamps:
                self._convert(audio_path, wav, deadline)
                return self._plain(wav, task_id, reporter, deadline)
            baseline = self._timeline(audio_path, wav, task_id, reporter, deadline)
            execution_registry.raise_if_stopped(task_id)
            if monotonic() >= deadline:
                self._require_fallback()
                return self._result(baseline, 0, 'timeout')
            with self._measure('asr_cloud_seconds'):
                return self._intervals(wav, baseline, task_id, reporter, deadline)
        finally:
            _best_effort_unlink(wav)

    def _plain(self, wav, task_id, reporter, deadline):
        self.last_duration = duration = _wav_duration(wav)
        if not duration:
            raise ProviderError('input', '音频为空或时长无效')
        size = max(1, self.settings.qwen_asr_chunk_seconds)
        chunks = _split_wav(wav, task_id + '-qwen', size, duration) if duration > size else [wav]
        extra_chunks = []
        output = []
        paid = 0
        reason = free_key = None
        try:
            if reporter:
                reporter.mark_transcribe_started(duration, len(chunks))
            with self._client() as client, self._measure('asr_cloud_seconds'):
                for idx, chunk in enumerate(chunks):
                    execution_registry.raise_if_stopped(task_id)
                    if free_key is None:
                        failed_error = None
                        try:
                            text = self._upload(client, chunk, task_id, deadline)
                            paid += 1
                        except ProviderError as error:
                            failed_error = error
                        if failed_error is not None:
                            if not self._authorization()[1]:
                                raise failed_error
                            free_key = qwen_sensevoice_key(self.settings)
                            if not free_key:
                                raise failed_error
                            reason = failed_error.category
                            failed_error = None
                            execution_registry.raise_if_stopped(task_id)
                            self._remaining(deadline)
                            free = UnifiedTranscriber(sensevoice_fallback_settings(self.settings, free_key))
                            free._deadline = deadline
                            try:
                                with self._measure('asr_preflight_seconds'):
                                    free._preflight(client)
                            finally:
                                self.diagnostics['asr_rate_limit_count'] += free.diagnostics['asr_rate_limit_count']
                            remaining_chunks = chunks[idx:]
                            rechunked = False
                            if (
                                idx == 0
                                and duration > 30
                                and len(chunks) > 1
                                and self.settings.siliconflow_asr_chunk_seconds > size
                            ):
                                sf_size = max(30, self.settings.siliconflow_asr_chunk_seconds)
                                remaining_chunks = _split_wav(wav, task_id + '-sf', sf_size, duration) if duration > sf_size else [wav]
                                extra_chunks = [c for c in remaining_chunks if c != wav]
                                rechunked = True
                                if reporter:
                                    reporter.mark_transcribe_started(duration, len(remaining_chunks))
                            if len(remaining_chunks) > 1 and self.settings.siliconflow_asr_max_workers > 1:
                                fallback_texts = [None] * len(remaining_chunks)
                                total_all = paid + len(remaining_chunks)
                                done_count = paid

                                def recognize_fb(sub_idx, failed=None):
                                    return self._upload(
                                        client,
                                        remaining_chunks[sub_idx],
                                        task_id,
                                        deadline,
                                        free_key=free_key,
                                        abort_event=failed,
                                    )

                                def accept_fb(sub_idx, value):
                                    nonlocal done_count
                                    if value is None:
                                        return
                                    fallback_texts[sub_idx] = value
                                    done_count += 1
                                    if reporter:
                                        reporter.on_transcribe_chunk(done_count, total_all)

                                self._parallel_chunks(len(remaining_chunks), recognize_fb, accept_fb, task_id, deadline)
                                output.extend(TranscriptSegment(text=t) for t in fallback_texts if t is not None)
                                break
                            if rechunked:
                                for fb_chunk in remaining_chunks:
                                    execution_registry.raise_if_stopped(task_id)
                                    text = self._upload(client, fb_chunk, task_id, deadline, free_key=free_key)
                                    output.append(TranscriptSegment(text=text))
                                    if reporter:
                                        reporter.on_transcribe_chunk(len(output), len(remaining_chunks))
                                break
                    if free_key is not None:
                        text = self._upload(client, chunk, task_id, deadline, free_key=free_key)
                    output.append(TranscriptSegment(text=text))
                    if reporter:
                        reporter.on_transcribe_chunk(len(output), len(chunks))
            execution_registry.raise_if_stopped(task_id)
            return self._result(output, paid, reason)
        finally:
            for chunk in chunks + extra_chunks:
                if chunk != wav:
                    _best_effort_unlink(chunk)

    def _timeline(self, audio_path, wav, task_id, reporter, deadline):
        if reporter:
            reporter.mark_transcribe_started(0, 1)

        def waiting(duration, total):
            if hasattr(reporter, 'mark_transcribe_waiting'):
                reporter.mark_transcribe_waiting(duration, total * 2)

        timeline_reporter = SimpleNamespace(
            mark_transcribe_started=lambda duration, total: reporter.mark_transcribe_started(duration, total * 2),
            mark_transcribe_waiting=waiting,
            on_transcribe_chunk=lambda done, total: reporter.on_transcribe_chunk(done, total * 2),
        ) if reporter else None

        # The caller owns the WAV. Older timeline adapters only accept the
        # original three arguments and need conversion after recognition.
        parameters = inspect.signature(self.local.transcribe).parameters
        options = {}
        if 'control_task_id' in parameters:
            options['control_task_id'] = task_id
        if 'deadline' in parameters:
            options['deadline'] = deadline
        if 'preconverted_wav' in parameters:
            self._convert(audio_path, wav, deadline)
            options['preconverted_wav'] = wav
        with self._measure('asr_timeline_seconds'):
            baseline = self.local.transcribe(audio_path, task_id + '-timeline', reporter=timeline_reporter, **options)
        self.last_duration = self.local.last_duration
        for key in ('asr_queue_seconds', 'asr_model_load_seconds', 'asr_inference_seconds',
                    'asr_worker_starts', 'asr_preflight_seconds'):
            if key in self.local.diagnostics:
                self.diagnostics[key] = self.local.diagnostics[key]
        if not baseline:
            raise ProviderError('empty', '未识别到可用的语音时间段')
        if reporter:
            reporter.mark_transcribe_started(self.last_duration, len(baseline) * 2)
            reporter.on_transcribe_chunk(len(baseline), len(baseline) * 2)
        if 'preconverted_wav' not in options and monotonic() < deadline:
            self._convert(audio_path, wav, deadline)
        return baseline

    def _intervals(self, wav, baseline, task_id, reporter, deadline):
        clip = wav.with_name(task_id + '-qwen-clip.wav')
        output = []
        paid = 0
        reason = None
        try:
            with wave.open(str(wav), 'rb') as source, self._client() as client:
                rate, frames = source.getframerate(), source.getnframes()
                intervals = []
                # Validate the entire timeline before spending on the first clip.
                for segment in baseline:
                    if not 0 <= segment.start < segment.end <= frames / rate + .1:
                        raise ProviderError('response', '离线时间段格式无效，未上传该音频')
                    first, last = round(segment.start * rate), min(frames, round(segment.end * rate))
                    if first >= last:
                        raise ProviderError('response', '音频片段为空，未上传该音频')
                    intervals.append((first, last))
                for segment, (first, last) in zip(baseline, intervals):
                    execution_registry.raise_if_stopped(task_id)
                    text = segment.text
                    if reason is None:
                        source.setpos(first)
                        with wave.open(str(clip), 'wb') as target:
                            target.setparams(source.getparams())
                            target.writeframes(source.readframes(last - first))
                        try:
                            text = self._upload(client, clip, task_id, deadline)
                            paid += 1
                        except ProviderError as error:
                            if not self.settings.qwen_fallback_authorized or not self._authorization()[1]:
                                raise
                            reason = error.category
                    if reason is not None:
                        self._require_fallback()
                    output.append(segment.model_copy(update={'text': text}))
                    if reporter:
                        reporter.on_transcribe_chunk(len(baseline) + len(output), len(baseline) * 2)
            execution_registry.raise_if_stopped(task_id)
            return self._result(output, paid, reason)
        finally:
            _best_effort_unlink(clip)
