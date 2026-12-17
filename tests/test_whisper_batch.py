import ctypes
from contextlib import contextmanager
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import wave

import pytest

from app.adapters import multi_asr as multi
from app.task_control import TaskInterrupted, execution_registry


@pytest.fixture
def worker():
    pytest.importorskip('faster_whisper')
    from app.adapters import whisper_worker
    return whisper_worker


def audio(tmp_path):
    path = tmp_path / 'speech.wav'
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        out.writeframes(b'\xff\x00' * 16000)
    return str(path)


def segment(text):
    return SimpleNamespace(start=0, end=1, text=text)


@pytest.mark.parametrize('vad_failure', ['empty', 'onnx'])
@pytest.mark.parametrize('mode', ['--batch', '--batch-manifest'])
def test_worker_batch_cli_loads_once_and_recovers_vad(tmp_path, worker, monkeypatch, capsys, vad_failure, mode):
    loads, calls = [], []

    class Model:
        def __init__(self, path, **kwargs):
            loads.append(kwargs)

        def transcribe(self, pcm, **options):
            calls.append(options)
            info = SimpleNamespace(duration=1, language='zh', language_probability=0.7)
            if len(calls) == 1:
                if vad_failure == 'onnx':
                    raise RuntimeError('onnxruntime VAD failed')
                return iter([]), info
            return iter([segment('你好')]), info

    monkeypatch.setattr(worker, 'WhisperModel', Model)
    monkeypatch.setattr(worker.os, 'cpu_count', lambda: 8)
    monkeypatch.setenv('FASTER_WHISPER_DEVICE', 'cpu')
    path = audio(tmp_path)
    paths = [path] * 3
    if mode == '--batch-manifest':
        manifest = tmp_path / 'chunks.json'
        manifest.write_text(json.dumps({'chunks': paths}), encoding='utf-8')
        paths = [str(manifest)]
    worker.main([mode, 'local-model', *paths])
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and all(line.isascii() for line in lines)
    payloads = [json.loads(line) for line in lines]
    assert all(p['segments'][0]['text'] == '你好' and p['inference_seconds'] >= 0 for p in payloads)
    assert payloads[0]['model_load_seconds'] >= 0
    assert [p['model_load_seconds'] for p in payloads[1:]] == [0, 0]
    assert len(loads) == 1 and loads[0]['cpu_threads'] == 6
    assert [c['vad_filter'] for c in calls] == [True, False, True, True]
    assert [c.get('language') for c in calls] == [None, None, 'zh', 'zh']
    assert all(c['beam_size'] == c['best_of'] == 1 and c['temperature'] == 0 for c in calls)


@pytest.mark.parametrize('fail_at', ['load', 'lazy'])
@pytest.mark.parametrize('device', ['auto', 'cuda'])
def test_batch_cuda_failure_restarts_only_failed_chunk_on_cpu(tmp_path, worker, monkeypatch, fail_at, device):
    loads, calls = [], []

    class Model:
        def __init__(self, path, **kwargs):
            self.device = kwargs['device']
            loads.append(self.device)
            if self.device == 'cuda' and fail_at == 'load':
                raise RuntimeError('CUDA unavailable')

        def transcribe(self, pcm, **options):
            calls.append(self.device)
            assert options['language'] == 'en' and options['beam_size'] == 2
            def generate():
                yield segment(self.device)
                if len(calls) == 2 and self.device == 'cuda':
                    raise RuntimeError('CUDA error')
            return generate(), SimpleNamespace(duration=1)

    monkeypatch.setattr(worker, 'WhisperModel', Model)
    monkeypatch.setattr(worker, 'cuda_device_count', lambda: 1)
    monkeypatch.setenv('FASTER_WHISPER_LANGUAGE', 'en')
    monkeypatch.setenv('FASTER_WHISPER_BEAM_SIZE', '2')
    results = worker.transcribe_batch('model', [audio(tmp_path)] * 3, device=device)
    if device == 'cuda':
        with pytest.raises(RuntimeError, match='CUDA'):
            list(results)
        assert loads == ['cuda']
        return
    result = list(results)
    assert loads == ['cuda', 'cpu']
    assert [p['device'] for p in result] == (['cuda', 'cpu', 'cpu'] if fail_at == 'lazy' else ['cpu'] * 3)
    assert all([s['text'] for s in p['segments']] == [p['device']] for p in result)


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object')
@pytest.mark.parametrize('stage', ['assign', 'resume'])
def test_worker_setup_failure_kills_suspended_process(stage, monkeypatch):
    original = multi._worker_job
    processes = []
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        processes.append(popen(*args, **kwargs))
        return processes[-1]

    @contextmanager
    def fail_assignment():
        with original() as (job, kernel):
            kernel.AssignProcessToJobObject = lambda *_: False
            yield job, kernel

    def fail_resume(*args):
        raise OSError('resume failed')

    monkeypatch.setattr(subprocess, 'Popen', launch)
    if stage == 'assign':
        monkeypatch.setattr(multi, '_worker_job', fail_assignment)
    else:
        monkeypatch.setattr(multi, '_resume_suspended_worker', fail_resume)
    with pytest.raises(OSError, match='Cannot own|resume failed'):
        multi._run_local_worker([sys.executable, '-c', 'pass'], env=os.environ.copy(), timeout=2)
    assert processes[0].poll() is not None and processes[0].stdout.closed


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object')
def test_suspended_worker_cannot_spawn_before_job_assignment(tmp_path, monkeypatch):
    marker = tmp_path / 'spawned'
    before_assignment = []
    original = multi._worker_job

    @contextmanager
    def delayed_job():
        with original() as (job, kernel):
            assign = kernel.AssignProcessToJobObject

            def delayed(*args):
                time.sleep(0.5)
                before_assignment.append(marker.exists())
                return assign(*args)

            kernel.AssignProcessToJobObject = delayed
            yield job, kernel

    monkeypatch.setattr(multi, '_worker_job', delayed_job)
    code = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(4)'], stdout=sys.stdout)
open({str(marker)!r}, 'w').close()
time.sleep(10)
"""
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        multi._run_local_whisper_batch([sys.executable, '-c', code], env=os.environ.copy(),
            per_chunk_timeout=1.5, deadline=started + 2, expected_chunks=1, on_chunk=lambda _: None)
    assert time.monotonic() - started < 3.5
    assert before_assignment == [False] and marker.exists()


@pytest.mark.parametrize('outcome', ['timeout', 'paused', 'deleted', 'success'])
def test_batch_live_stream_and_process_tree_cleanup(tmp_path, outcome, monkeypatch):
    joins = []
    streams = []

    class Reader(multi.threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.stream = kwargs['args'][0]
            streams.append(self.stream)

        def join(self, timeout=None):
            closed = self.stream.closed
            super().join(timeout)
            joins.append((closed, timeout, self.is_alive()))

    monkeypatch.setattr(multi, 'threading', SimpleNamespace(Thread=Reader))
    ack = tmp_path / 'first.ack'
    code = f"""
import json, pathlib, subprocess, time, sys
ack = pathlib.Path({str(ack)!r})
child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'])
print(json.dumps(dict(pid=child.pid)), flush=True)
while not ack.exists():
    time.sleep(.01)
if {outcome == 'success'}:
    child.kill()
    child.wait()
    print('{{"second":true}}', flush=True)
else:
    time.sleep(30)
"""
    events = []
    task = 'stream-' + outcome
    handle = execution_registry.begin(task, 1)

    def on_chunk(data):
        events.append(data)
        if len(events) == 1:
            ack.touch()
            if outcome in ('paused', 'deleted'):
                execution_registry.request_stop(task, outcome)

    def run():
        multi._run_local_whisper_batch([sys.executable, '-c', code], env=os.environ.copy(),
            per_chunk_timeout=2, deadline=time.monotonic() + 10, expected_chunks=2,
            on_chunk=on_chunk, task_id=task)

    started = time.monotonic()
    try:
        if outcome == 'success':
            run()
            assert events[1] == {'second': True}
        else:
            with pytest.raises(subprocess.TimeoutExpired if outcome == 'timeout' else TaskInterrupted):
                run()
            assert len(events) == 1
        assert time.monotonic() - started < 12
        assert joins == [(False, 2.0, False)]
        assert streams[0].closed
        assert not handle._processes
    finally:
        execution_registry.end(handle)
    pid = events[0]['pid']
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        proc = kernel.OpenProcess(0x100000, False, pid)
        if proc:
            try:
                assert kernel.WaitForSingleObject(proc, 1000) == 0
            finally:
                kernel.CloseHandle(proc)
    elif sys.platform.startswith('linux'):
        from pathlib import Path
        stat = Path(f'/proc/{pid}/stat')
        assert not stat.exists() or stat.read_text().split()[2] == 'Z'
