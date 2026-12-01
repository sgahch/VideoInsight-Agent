from types import SimpleNamespace
import wave
import pytest

pytest.importorskip('faster_whisper')
from app.adapters import whisper_worker as worker


def source_audio(tmp_path):
    source = tmp_path / 'speech.wav'
    with wave.open(str(source), 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', ''))
        audio.writeframes(b'\0\0' * 16000)
    return source


def test_auto_device_uses_available_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'cuda_device_count', lambda: 1, raising=False)
    class Model:
        def __init__(self, path, **options):
            self.device = options['device']
        def transcribe(self, pcm, **options):
            return iter([SimpleNamespace(start=0, end=1, text=self.device)]), SimpleNamespace(duration=1)
    monkeypatch.setattr(worker, 'WhisperModel', Model)
    result = worker.transcribe_audio('local-model', source_audio(tmp_path), device='auto')
    assert result['device'] == 'cuda'
    assert result['segments'][0]['text'] == 'cuda'


def test_lazy_cuda_failure_retries_on_cpu_and_discards_partial_gpu_output(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'cuda_device_count', lambda: 1, raising=False)
    class Model:
        def __init__(self, path, **options):
            self.device = options['device']
        def transcribe(self, pcm, **options):
            def segments():
                yield SimpleNamespace(start=0, end=1, text=self.device)
                if self.device == 'cuda':
                    raise RuntimeError('missing CUDA runtime')
            return segments(), SimpleNamespace(duration=1)
    monkeypatch.setattr(worker, 'WhisperModel', Model)
    result = worker.transcribe_audio('local-model', source_audio(tmp_path), device='auto')
    assert result['device'] == 'cpu'
    assert [s['text'] for s in result['segments']] == ['cpu']
