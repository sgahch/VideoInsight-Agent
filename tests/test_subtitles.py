import pytest
from app.schemas import TranscriptSegment
from app.subtitles import read_subtitles, render_subtitles

def test_srt_vtt_preserve_fractional_timing_and_order():
    rows=[TranscriptSegment(start=1.234,end=3.456,text='测试字幕')]
    assert '00:00:01,234 --> 00:00:03,456' in render_subtitles(rows,'srt')
    assert render_subtitles(rows,'vtt').startswith('WEBVTT\n\n')
    assert '00:00:01.234 --> 00:00:03.456' in render_subtitles(rows,'vtt')

def test_empty_or_invalid_segments_are_not_fake_subtitles():
    for rows in [[],[TranscriptSegment(start=3,end=2,text='invalid')]]:
        with pytest.raises(ValueError):render_subtitles(rows,'srt')

def test_subtitles_missing_or_other_owner_returns_404(monkeypatch):
    import app.main as main
    from fastapi.testclient import TestClient
    monkeypatch.setattr(main,'_owned_task',lambda *args:None)
    response=TestClient(main.app,raise_server_exceptions=False).get('/tasks/missing/subtitles')
    assert response.status_code==404


@pytest.mark.parametrize("extension, text", [
    ("SRT", "1\r\n00:00:01,234 --> 00:00:03,456\r\n第一行\r\n第二行\r\n\r\n"
            "2\r\n00:00:03,000 --> 00:00:03,001\r\n结束"),
    ("vtt", "WEBVTT demo\n\nNOTE 此段是注释\n不会进入原文\n\nSTYLE\n::cue { color: red }\n\n"
            "speaker-a\n00:01.234 --> 00:03.456 align:start\n<b>第一行</b>\n第二行\n\n"
            "00:03.000 --> 00:03.001\n结束"),
])
def test_import_preserves_multiline_overlapping_cues_and_milliseconds(tmp_path, extension, text):
    path = tmp_path / f"lesson.{extension}"
    path.write_bytes(text.encode("utf-8-sig"))
    expected = [
        TranscriptSegment(start=1.234, end=3.456, text="第一行\n第二行"),
        TranscriptSegment(start=3.000, end=3.001, text="结束"),
    ]
    assert read_subtitles(path) == expected
    for fmt in ("srt", "vtt"):
        exported = tmp_path / f"导出.{fmt}"
        exported.write_text(render_subtitles(expected, fmt), encoding="utf-8")
        assert read_subtitles(exported) == expected


@pytest.mark.parametrize("filename, payload, explanation", [
    ("bad.srt", b"1\n00:00:04,000 --> 00:00:01,000\ntext", "第 2 行"),
    ("bad.srt", b"1\n00:72:00,000 --> 00:73:00,000\ntext", "第 2 行"),
    ("bad.srt", b"1\n00:00:01,000 --> 00:00:02,000\na\n2\n00:00:04,000 --> 00:00:05,000\nb", "第 5 行"),
    ("bad.vtt", b"not a VTT\n", "WEBVTT"),
    ("empty.vtt", b"WEBVTT\n\nNOTE no captions\n", "字幕片段"),
    ("binary.srt", b"\xff\x80", "编码"),
])
def test_unreadable_subtitles_report_the_problem(tmp_path, filename, payload, explanation):
    from app.errors import WorkflowError
    path = tmp_path / filename
    path.write_bytes(payload)
    with pytest.raises(WorkflowError, match=explanation):
        read_subtitles(path)


@pytest.mark.parametrize("fmt", ["srt", "vtt"])
def test_round_trip_keeps_literal_markup_in_technical_captions(tmp_path, fmt):
    path = tmp_path / "technical.vtt"
    path.write_text("WEBVTT\n\n00:00.000 --> 00:01.234\n<v 讲师>示例 &lt;i&gt; 和 &amp;lt;", encoding="utf-16")
    segments = read_subtitles(path)
    assert segments[0].speaker == "讲师"
    assert segments[0].text == "讲师: 示例 <i> 和 &lt;"
    out = tmp_path / f"roundtrip.{fmt}"
    out.write_text(render_subtitles(segments, fmt), encoding="utf-8")
    assert read_subtitles(out) == segments


@pytest.mark.parametrize("fmt", ["vtt", "srt"])
def test_two_named_voices_share_one_cue_time(tmp_path, fmt):
    path = tmp_path / "talk.vtt"
    path.write_text("WEBVTT\n\n00:01.000 --> 00:08.000\n<v 林澈>你好。</v><v 徐宁>你好！</v>", encoding="utf-8")
    rows = read_subtitles(path)
    assert len(rows) == 1 and rows[0].speaker is None
    assert rows[0].cue_voices == ["林澈", "徐宁"]
    output = tmp_path / ("copy." + fmt)
    output.write_text(render_subtitles(rows, fmt), encoding="utf-8")
    assert read_subtitles(output) == rows
