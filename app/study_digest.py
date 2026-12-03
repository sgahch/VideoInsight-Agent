"""Ports of Digest for Bilibili's transcript splitting and translation helpers."""
from __future__ import annotations

import json
import re
from typing import Protocol, TypeVar

# MIT, biuworks/bilibili-digest at 834d857fc85c30da3e9214fa611862ea8832a1db.
# See lib/transcript.js, lib/ai.js and THIRD_PARTY_NOTICES.md.
_CJK = re.compile(r"[\u3400-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")
_BOUNDARIES = (
    re.compile(r"""[.!?。！？]+["')\]”’）】」』]*\s*"""),
    re.compile(r"[;:；：]\s*"),
    re.compile(r"[,，]\s*"),
    re.compile(r"\s"),
)
_JSON_DELIMITERS = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')


class HasText(Protocol):
    @property
    def text(self) -> str: ...


_Segment = TypeVar("_Segment", bound=HasText)


def split_oversized_thought(text: str) -> list[tuple[int, str]]:
    """Port splitOversizedThought, retaining verbatim text and source offsets."""
    if not text:
        return []
    max_chars = 160 if has_chinese_density(text) else 320
    lower_bound = int(max_chars * 0.55)
    parts = []
    start = 0
    while start < len(text):
        while start < len(text) and text[start].isspace():
            start += 1
        if start == len(text):
            break
        if len(text) - start <= max_chars:
            parts.append((start, text[start:].rstrip()))
            break

        window = text[start:start + max_chars + 1]
        cut = 0
        for pattern in _BOUNDARIES:
            cut = max((match.end() for match in pattern.finditer(window)
                       if match.start() >= lower_bound), default=0)
            if cut:
                break
        end = start + (cut or max_chars)
        parts.append((start, text[start:end].rstrip()))
        start = end
    return parts


def has_chinese_density(text: str) -> bool:
    return bool(text) and len(_CJK.findall(text)) / len(text) > 0.3


def plan_segment_batches(segments: list[_Segment], *, max_segments: int,
                         max_chars: int) -> list[list[_Segment]]:
    """Port planSegmentBatches, keeping overlength single entries on their own."""
    batches = []
    current = []
    chars = 0
    for segment in segments:
        text = segment.text
        if not text:
            continue
        would_overflow = len(current) >= max_segments or (current and chars + len(text) > max_chars)
        if would_overflow:
            batches.append(current)
            current = []
            chars = 0
        current.append(segment)
        chars += len(text)
    if current:
        batches.append(current)
    return batches


def parse_loose_json(text: str):
    """Port parseLooseJson's extraction of a complete JSON object."""
    cleaned = text.strip()
    first, last = cleaned.find("{"), cleaned.rfind("}")
    if first != -1 and last > first:
        cleaned = cleaned[first:last + 1]
    try:
        return json.loads(cleaned)
    except ValueError:
        # Remove structural trailing commas without changing text inside a string.
        without_commas = _JSON_DELIMITERS.sub(lambda match: "" if match[0] == "," else match[0], cleaned)
        return json.loads(without_commas)


def align_translated_segments(rows: list[dict], sources: dict[int, str], language: str) -> dict[int, str]:
    """Port alignSegmentBatch and looksLikeTranslation. Never align by row order."""
    by_id = {str(key): key for key in sources}
    seen: set[int] = set()
    accepted: dict[int, str] = {}
    for row in rows:
        key = by_id.get(str(row.get("id")))
        if key is None or key in seen:
            continue
        seen.add(key)
        value = row.get("text")
        if not isinstance(value, str) or not (text := value.strip()):
            continue
        source = sources[key]
        if language == "en":
            source_cjk = len(_CJK.findall(source))
            if source_cjk >= 10 and len(_CJK.findall(text)) >= source_cjk / 2:
                continue
        elif len(_LATIN.findall(source)) >= 20 and not _CJK.search(text):
            continue
        accepted[key] = text[:2400]
    return accepted
