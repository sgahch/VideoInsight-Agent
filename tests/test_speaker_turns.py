from app.adapters.speaker_worker import assign_turns
from app.schemas import TranscriptSegment


def test_recurring_speaker_and_mixed_cue_keep_attribution_honest():
    segments = [TranscriptSegment(start=n, end=n+4, text="一句原话。") for n in (0, 4, 8, 12, 16)]
    assign_turns(segments, [(0, 4, 6), (4, 8, 2), (8, 12, 6), (12, 14, 2), (14, 16, 6)])
    assert [s.speaker for s in segments] == ["讲话人 1", "讲话人 2", "讲话人 1", None, None]
