"""Offline whole-recording diarization for 16 kHz mono PCM input."""
from collections import defaultdict
import json
from pathlib import Path
import sys
import wave


def assign_turns(segments, turns):
    """Only label an ASR cue when one voice clearly dominates its speaking time."""
    first = 0
    names = {}
    for segment in segments:
        while first < len(turns) and turns[first][1] <= segment.start:
            first += 1
        durations = defaultdict(float)
        for index in range(first, len(turns)):
            left, right, voice = turns[index]
            if left >= segment.end:
                break
            overlap = min(segment.end, right) - max(segment.start, left)
            if overlap > 0:
                durations[voice] += overlap
        if not durations or segment.speaker:
            continue
        voice = max(durations, key=durations.get)
        if durations[voice] >= .7 * sum(durations.values()) and durations[voice] >= .35 * (segment.end - segment.start):
            segment.speaker = names.setdefault(voice, f"讲话人 {len(names) + 1}")


def detect(directory, wav):
    import numpy as np
    import sherpa_onnx as so

    config = so.OfflineSpeakerDiarizationConfig(
        segmentation=so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(directory / "segmentation.onnx"))),
        embedding=so.SpeakerEmbeddingExtractorConfig(model=str(directory / "embedding.onnx")),
        clustering=so.FastClusteringConfig(num_clusters=-1, threshold=.5),
        min_duration_on=.3, min_duration_off=.5)
    if not config.validate():
        raise ValueError("missing speaker model")
    with wave.open(str(wav)) as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (16000, 1, 2):
            raise ValueError("expected 16 kHz mono signed 16-bit PCM")
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype("float32")
    samples /= 32768
    turns = so.OfflineSpeakerDiarization(config).process(samples).sort_by_start_time()
    return [(turn.start, turn.end, turn.speaker) for turn in turns]


if __name__ == "__main__":
    print(json.dumps(detect(Path(sys.argv[1]), Path(sys.argv[2]))))
