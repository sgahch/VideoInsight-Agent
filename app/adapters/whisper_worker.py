"""One offline inference process; exiting releases CPU and GPU model memory."""
import ctypes
import json
import os
from pathlib import Path
import sys
import wave
import numpy as np
from faster_whisper import WhisperModel
from ctranslate2 import get_cuda_device_count as cuda_device_count


def transcribe_audio(model_path, audio_path, *, device='auto', cuda_library_path=''):
    if device not in ('auto', 'cpu', 'cuda'):
        raise ValueError('Whisper device must be auto, cpu or cuda')
    with wave.open(str(audio_path), "rb") as audio:
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getframerate() != 16000:
            raise ValueError("Expected mono 16k PCM")
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype(np.float32) / 32768.0

    def recognize(selected_device):
        libraries = []
        if selected_device == 'cuda' and cuda_library_path and os.name == 'nt':
            root = Path(cuda_library_path).resolve(strict=True)
            os.environ['PATH'] = str(root) + os.pathsep + os.environ.get('PATH', '')
            # CTranslate2 loads these by name; keep their full-path handles alive.
            for name in ('cublasLt64_12.dll', 'cublas64_12.dll'):
                libraries.append(ctypes.WinDLL(str(root / name)))
        model = WhisperModel(model_path, device=selected_device,
                             compute_type='int8_float16' if selected_device == 'cuda' else 'int8',
                             cpu_threads=min(4, os.cpu_count() or 1),
                             num_workers=1, local_files_only=True)
        segments, info = model.transcribe(pcm, beam_size=3, vad_filter=False,
                                         condition_on_previous_text=False)
        # Inference is lazy: CUDA errors can occur while consuming the iterator.
        return {'segments': [{'start': s.start, 'end': s.end, 'text': s.text} for s in segments],
                'duration': info.duration, 'device': selected_device}

    if device == 'cpu':
        return recognize('cpu')
    try:
        if device == 'cuda' or cuda_device_count() > 0:
            return recognize('cuda')
    except (RuntimeError, OSError):
        if device == 'cuda':
            raise
        print('Whisper CUDA unavailable; using local CPU inference.', file=sys.stderr)
    return recognize('cpu')


if __name__ == "__main__":
    from app.config import settings
    result = transcribe_audio(sys.argv[1], sys.argv[2], device=settings.offline_asr_device,
                              cuda_library_path=settings.offline_asr_cuda_library_path)
    print(json.dumps(result, ensure_ascii=True))
