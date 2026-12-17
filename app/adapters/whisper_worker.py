"""One offline inference process; exiting releases CPU and GPU model memory."""
import ctypes
import json
import math
from time import monotonic
import os
from pathlib import Path
import sys
import wave
import numpy as np
from faster_whisper import WhisperModel
from ctranslate2 import get_cuda_device_count as cuda_device_count


def _number(name, default, minimum):
    try:
        value = type(default)(os.getenv('FASTER_WHISPER_' + name, str(default)))
        if math.isfinite(value) and value >= minimum:
            return value
    except (ValueError, OverflowError):
        pass
    return default


def _options():
    count = os.cpu_count() or 1
    auto = min(6, max(1, count - 2)) if count >= 6 else min(4, max(1, count))
    threads = _number('CPU_THREADS', 0, 0) or auto
    vad = os.getenv('FASTER_WHISPER_VAD_FILTER', 'true').strip().lower()
    return threads, dict(
        beam_size=_number('BEAM_SIZE', 1, 1),
        best_of=_number('BEST_OF', 1, 1),
        temperature=_number('TEMPERATURE', 0.0, 0),
        language=os.getenv('FASTER_WHISPER_LANGUAGE', '').strip() or None,
        vad_filter=vad not in ('0', 'false', 'no', 'off', 'n'),
        condition_on_previous_text=False,
    )


def _read_pcm(audio_path):
    with wave.open(str(audio_path), "rb") as audio:
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getframerate() != 16000:
            raise ValueError("Expected mono 16k PCM")
        return np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype(np.float32) / 32768.0


def _infer(model, pcm, options):
    def decode(**params):
        segments, info = model.transcribe(pcm, **params)
        # Materialize before publishing anything: CUDA can fail on a lazy iterator.
        return [{'start': s.start, 'end': s.end, 'text': s.text} for s in segments], info

    if not options['vad_filter']:
        return decode(**options)
    try:
        segments, info = decode(**options)
    except Exception as exc:
        # onnxruntime uses multiple native exception types. Other failures
        # (including CUDA errors) must reach the device fallback below.
        description = f'{type(exc).__module__} {exc}'.lower()
        if not any(word in description for word in ('onnx', 'vad', 'silero')):
            raise
    else:
        if segments or not pcm.size or np.mean(pcm * pcm) <= 1e-8:
            return segments, info
    return decode(**dict(options, vad_filter=False))


def transcribe_batch(model_path, audio_paths, *, device='auto', cuda_library_path=''):
    if device not in ('auto', 'cpu', 'cuda'):
        raise ValueError('Whisper device must be auto, cpu or cuda')
    auto = device == 'auto'
    if auto:
        try:
            device = 'cuda' if cuda_device_count() > 0 else 'cpu'
        except (RuntimeError, OSError):
            device = 'cpu'
    threads, options = _options()
    libraries = []
    model = None
    for index, path in enumerate(audio_paths):
        pcm = _read_pcm(path)
        load_seconds = inference_seconds = 0.0
        while True:
            try:
                if model is None:
                    start = monotonic()
                    try:
                        if device == 'cuda' and cuda_library_path and os.name == 'nt':
                            root = Path(cuda_library_path).resolve(strict=True)
                            os.environ['PATH'] = str(root) + os.pathsep + os.environ.get('PATH', '')
                            for name in ('cublasLt64_12.dll', 'cublas64_12.dll'):
                                libraries.append(ctypes.WinDLL(str(root / name)))
                        model = WhisperModel(model_path, device=device,
                                             compute_type='int8_float16' if device == 'cuda' else 'int8',
                                             cpu_threads=threads, num_workers=1, local_files_only=True)
                    finally:
                        load_seconds += monotonic() - start
                start = monotonic()
                try:
                    segments, info = _infer(model, pcm, options)
                finally:
                    inference_seconds += monotonic() - start
                break
            except (RuntimeError, OSError):
                if device != 'cuda' or not auto:
                    raise
                model = None
                device = 'cpu'
                print('Whisper CUDA unavailable; using local CPU inference.', file=sys.stderr)
        if index == 0 and not options['language'] and (getattr(info, 'language_probability', 0.0) or 0) >= 0.7:
            options['language'] = getattr(info, 'language', None)
        yield {'segments': segments, 'duration': info.duration, 'device': device,
               'model_load_seconds': load_seconds, 'inference_seconds': inference_seconds}


def transcribe_audio(model_path, audio_path, *, device='auto', cuda_library_path=''):
    return next(transcribe_batch(model_path, [audio_path], device=device,
                                 cuda_library_path=cuda_library_path))


def main(args):
    batch = args[0] in ('--batch', '--batch-manifest')
    model, *paths = args[1:] if batch else args
    if args[0] == '--batch-manifest':
        manifest, = paths
        paths = json.loads(Path(manifest).read_text(encoding='utf-8'))['chunks']
        if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
            raise SystemExit('Invalid Whisper batch manifest')
    if not paths or (not batch and len(paths) != 1):
        raise SystemExit('Expected [--batch] model_path audio_path [audio_path ...]')
    config = dict(device=os.getenv('FASTER_WHISPER_DEVICE', 'auto'),
                  cuda_library_path=os.getenv('FASTER_WHISPER_CUDA_LIBRARY_PATH', ''))
    results = (transcribe_batch(model, paths, **config) if batch
               else [transcribe_audio(model, paths[0], **config)])
    for result in results:
        print(json.dumps(result, ensure_ascii=True, separators=(',', ':')), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
