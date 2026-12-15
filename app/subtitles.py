import codecs
from html import escape, unescape
from itertools import groupby
import math
from pathlib import Path
import re

from app.errors import WorkflowError
from app.schemas import TranscriptSegment


MAX_SUBTITLE_BYTES = 8 * 1024 * 1024
_STAMP = r"(?:(?:[0-9]{2,6}):)?[0-5][0-9]:[0-5][0-9][.,][0-9]{3}"
_TIMING = re.compile(rf"({_STAMP})[ \t]+-->[ \t]+({_STAMP})(?:[ \t]+(.*))?")
_CUE_TAG = re.compile(
    rf"</?(?:b|i|u|c|v|lang|ruby|rt|font)(?:[.\s][^<>\n]*)?>|<{_STAMP}>", re.I
)


def is_subtitle_file(filename: str | Path) -> bool:
    return Path(filename).suffix.lower() in {".srt", ".vtt"}


def _seconds(stamp: str) -> float:
    clock, millis = re.split("[.,]", stamp)
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total + int(millis) / 1000


def _cue_text(text: str) -> str:
    def plain_tag(match: re.Match) -> str:
        voice = re.fullmatch(r"<v\s+([^>]+)>", match[0], re.I)
        return f"{voice[1].strip()}: " if voice else ""
    return unescape(_CUE_TAG.sub(plain_tag, text)).strip()


def read_subtitles(path: Path) -> list[TranscriptSegment]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_SUBTITLE_BYTES + 1)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise WorkflowError("字幕超过 8 MiB，请拆分后导入。")
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        raise WorkflowError("无法读取字幕编码，请另存为 UTF-8 后上传。") from None
    if "\x00" in text:
        raise WorkflowError("字幕包含无效字符，请检查文件编码并另存为 UTF-8。")

    lines = enumerate(text.splitlines(), 1)
    blocks = (list(group) for nonempty, group in groupby(lines, key=lambda row: bool(row[1].strip())) if nonempty)
    vtt = path.suffix.lower() == ".vtt"
    if vtt:
        header = next(blocks, [])
        if not header or not re.fullmatch(r"WEBVTT(?:[ \t].*)?", header[0][1]):
            raise WorkflowError("VTT 字幕开头缺少 WEBVTT 标记。")
        if any("-->" in line for _, line in header):
            raise WorkflowError("请在 WEBVTT 文件头与首个字幕片段之间留一行空行。")

    segments = []
    for block in blocks:
        first = block[0][1].strip()
        if vtt and (first in {"STYLE", "REGION"} or re.match(r"^NOTE(?:[ \t]|$)", first)):
            continue
        # A VTT cue may have a label. An SRT cue may have a numeric sequence number.
        has_label = "-->" not in first and (vtt or first.isdecimal())
        offset = int(has_label)
        if len(block) <= offset:
            raise WorkflowError(f"字幕第 {block[0][0]} 行缺少时间轴。")
        number, timing = block[offset]
        match = _TIMING.fullmatch(timing.strip())
        if not match:
            raise WorkflowError(f"字幕第 {number} 行时间轴无效，请核对起止时间。")
        start, end = _seconds(match[1]), _seconds(match[2])
        if end <= start:
            raise WorkflowError(f"字幕第 {number} 行结束时间必须晚于开始时间。")
        body = block[offset + 1:]
        for line_no, line in body:
            if _TIMING.fullmatch(line.strip()):
                raise WorkflowError(f"字幕第 {line_no} 行前缺少分隔片段的空行。")
        raw_caption = "\n".join(line for _, line in body)
        voices = re.findall(r"<v\s+([^>\n]+)>", raw_caption, re.I) if vtt else []
        speaker = unescape(voices[0]).strip() if voices and len(set(voices)) == 1 else None
        cue_voices = list(dict.fromkeys(unescape(v).strip() for v in voices)) if not speaker else []
        if cue_voices:
            raw_caption = re.sub(r"(?<!^)(?<!\n)(?=<v\s)", "\n", raw_caption, flags=re.I)
        caption = _cue_text(raw_caption)
        # SRT has no voice element; a conventional "Name: " prefix survives export.
        if not voices:
            names = list(dict.fromkeys(v.strip() for v in re.findall(r"^([^\n:<>{}]{1,32}):[ \t]+", caption, re.M)))
            if len(names) == 1:
                speaker = names[0]
            elif names:
                cue_voices = names
        if not caption:
            raise WorkflowError(f"字幕第 {number} 行的时间轴缺少正文。")
        segments.append(TranscriptSegment(start=start, end=end, text=caption, speaker=speaker, cue_voices=cue_voices))
    if not segments:
        raise WorkflowError("文件中没有可读取的字幕片段，请检查字幕内容。")
    return segments

def render_subtitles(segments, format):
    if format not in ('srt','vtt') or not segments: raise ValueError('No timestamped transcript')
    def stamp(seconds):
        ms=round(seconds*1000)
        return f'{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}{"," if format=="srt" else "."}{ms%1000:03}'
    lines=['WEBVTT\n'] if format=='vtt' else []
    for index,s in enumerate(segments,1):
        if not math.isfinite(s.start) or not math.isfinite(s.end) or not 0<=s.start<s.end: raise ValueError('Invalid timestamps')
        text = s.text.strip()
        if s.speaker:
            prefix = s.speaker + ": "
            speech = text.removeprefix(prefix)
            if format == "vtt":
                body = f"<v {escape(s.speaker)}>{escape(speech, quote=False)}</v>"
            else:
                body = escape(prefix + speech, quote=False)
        elif s.cue_voices and format == "vtt":
            voice_lines = []
            for line in text.splitlines():
                name, separator, speech = line.partition(": ")
                if separator and name in s.cue_voices:
                    voice_lines.append(f"<v {escape(name)}>{escape(speech, quote=False)}</v>")
                else:
                    voice_lines.append(escape(line, quote=False))
            body = "\n".join(voice_lines)
        else:
            body = escape(text, quote=False)
        lines.append(f'{index}\n{stamp(s.start)} --> {stamp(s.end)}\n{body}\n')
    return '\n'.join(lines)
