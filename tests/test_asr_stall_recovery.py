from dataclasses import replace
from types import SimpleNamespace
import json
import wave

import app.adapters.multi_asr as multi
import app.progress as progress
from app.config import Settings


def test_offline_queue_wait_uses_task_budget_and_preserves_inference_budget(tmp_path, monkeypatch):
    clock = [0.0]
    waits = []
    monkeypatch.setattr(multi, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(multi, 'offline_configuration_issue', lambda _: None)

    def acquire(*, timeout):
        waits.append(timeout)
        assert 0 < timeout <= 0.5, 'wait must stay interruptible'
        clock[0] += timeout
        return clock[0] >= 200

    monkeypatch.setattr(multi, '_LOCAL_GATE', SimpleNamespace(acquire=acquire, release=lambda: None))
    model = tmp_path / 'model'
    model.mkdir()
    source = tmp_path / 'speech.wav'
    with wave.open(str(source), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        out.writeframes(b'\0\0' * 16000)
    cfg = replace(Settings(), asr_provider='faster_whisper', asr_timeout_seconds=180,
                  asr_task_timeout_seconds=600, faster_whisper_model_path=str(model))
    engine = multi.UnifiedTranscriber(cfg, SimpleNamespace(
        convert_to_wav16k=lambda src, dst: dst.write_bytes(src.read_bytes())))

    def run(*args, **kwargs):
        assert kwargs['timeout'] == 180
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            'segments': [{'start': 0, 'end': 1, 'text': 'queue recovered'}]}).encode())

    monkeypatch.setattr(multi, '_run_local_worker', run)
    assert engine.transcribe(source, 'queued-local')[0].text == 'queue recovered'
    assert 180 < sum(waits) == 200
    assert engine.diagnostics['asr_queue_seconds'] == 200


def test_elapsed_time_cannot_fill_unfinished_transcription(tmp_path, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(progress.time, 'monotonic', lambda: clock[0])
    reporter = progress.ProgressReporter('slow-local', 'transcript', False)
    try:
        reporter.mark_download_done(600)
        reporter.mark_transcribe_started(600, 10)
        reporter.on_transcribe_chunk(1, 10)
        first = progress.get_snapshot('slow-local', tmp_path)
        clock[0] += 1800
        later = progress.get_snapshot('slow-local', tmp_path)
        assert later['transcribe_done'] == 1
        assert later['progress'] <= first['progress'] + 1
        assert later['progress'] < 30
    finally:
        progress.drop_tracker('slow-local')


def test_qwen_reports_local_timeline_progress_before_paid_requests(tmp_path, monkeypatch):
    from app.adapters.paid_asr import PaidQwenTranscriber
    monkeypatch.setattr('app.adapters.paid_asr.offline_configuration_issue', lambda _: None)
    engine = PaidQwenTranscriber(replace(Settings(), qwen_asr_authorized=True,
        qwen_asr_api_key='test-key', asr_provider='siliconflow_qwen'))
    events = []
    reporter = SimpleNamespace(
        mark_transcribe_started=lambda *args: events.append(('start', args)),
        on_transcribe_chunk=lambda *args: events.append(('chunk', args)))

    def local(path, task_id, reporter=None):
        assert reporter is not None, 'timeline preparation must report progress'
        reporter.mark_transcribe_started(120, 2)
        reporter.on_transcribe_chunk(1, 2)
        assert events[-1][0] == 'chunk'
        raise multi.ProviderError('timeout', 'test stops before any paid upload')

    monkeypatch.setattr(engine.local, 'transcribe', local)
    import pytest
    with pytest.raises(multi.ProviderError):
        engine.transcribe(tmp_path / 'speech.wav', 'qwen', reporter)


def test_local_worker_timeout_stops_spawned_child(tmp_path):
    import ctypes
    import os
    import subprocess
    import sys
    import time
    import pytest
    if os.name != 'nt':
        pytest.skip('Windows interpreter launcher regression')
    marker = tmp_path / 'child.pid'
    code = (
        'import subprocess,sys,time,pathlib; '
        'child=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"]); '
        f'pathlib.Path({str(marker)!r}).write_text(str(child.pid)); '
        'time.sleep(60)'
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        multi._run_local_worker([sys.executable, '-c', code], env=os.environ.copy(), timeout=3)
    assert time.monotonic() - started < 15, 'timeout waited for the child to exit naturally'
    pid = int(marker.read_text())
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if handle:
        try:
            code = ctypes.c_ulong()
            assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            assert code.value != 259, 'timed-out worker left a running child'
        finally:
            kernel.CloseHandle(handle)
