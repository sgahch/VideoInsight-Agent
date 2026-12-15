"""Pure, stateless 20-message tiered chat memory and cache-first message builder.

Separates storage history (full DB/localStorage) from active model memory:
- Keeps up to the latest 10 completed (user, assistant) turns (20 messages).
- L1 Hot Window: latest 3 turns (6 messages) as native alternating messages,
  with smart structural folding on older hot assistant replies (> 1,400 chars)
  and a 9,000-char combined hard budget.
- L2 Warm Digest: earlier 7 turns (14 messages) compressed deterministically at
  zero extra LLM cost into a <= 2,800-char structured summary that preserves
  user intent, core conclusions, numbers/entities, and key table/code signals.
- Static Prefix: fixed system prompt + fixed source transcript + fixed assistant
  acknowledgement stay byte-identical across turns to maximize KV Prompt Cache.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any

MEMORY_MAX_TURNS = 10  # 20 messages
MEMORY_HOT_TURNS = 3   # 6 messages
MEMORY_HOT_BUDGET_CHARS = 9_000
MEMORY_WARM_BUDGET_CHARS = 2_800
PROJECT_TRANSCRIPT_BUDGET_CHARS = 150_000
SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS = 150_000

STATIC_ACK_TEXT = "已收到上述参考资料。"

_OLD_CITATION_RE = re.compile(r"\[(?:视频\s*\d+|S\d+)\]")
_HEADING_RE = re.compile(r"^\s*#{1,4}\s+(.+)$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+(.+)$")
_TABLE_DELIM_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


@dataclass(frozen=True)
class CompletedTurn:
    user: str
    assistant: str


def _escape_boundary_tags(text: str) -> str:
    return (
        text.replace("<history_summary>", "＜history_summary＞")
        .replace("</history_summary>", "＜/history_summary＞")
        .replace("<source_transcript", "＜source_transcript")
        .replace("</source_transcript>", "＜/source_transcript＞")
    )


def sanitize_historical_citations(text: str) -> str:
    """Neutralize positional source citations ([视频 N] / [S#]) from past turns so they cannot misbind."""
    return _OLD_CITATION_RE.sub("(历史出处)", text)


def normalize_completed_turns(
    history: list[dict[str, Any]] | None,
    *,
    max_turns: int = MEMORY_MAX_TURNS,
) -> list[CompletedTurn]:
    """Extract up to the latest `max_turns` valid adjacent (user, assistant) turns.

    - Only accepts 'user' and 'assistant' roles (rejects spoofed system/developer/tool).
    - Skips empty/whitespace-only entries and orphan messages without misaligning later pairs.
    """
    if not history or max_turns <= 0:
        return []
    cleaned: list[tuple[str, str]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(item.get("content", "") or "").strip()
        if not content:
            continue
        cleaned.append((role, content))

    turns: list[CompletedTurn] = []
    i = 0
    while i < len(cleaned) - 1:
        role_a, text_a = cleaned[i]
        role_b, text_b = cleaned[i + 1]
        if role_a == "user" and role_b == "assistant":
            turns.append(CompletedTurn(user=text_a, assistant=text_b))
            i += 2
        else:
            i += 1
    return turns[-max_turns:]


def _compact_table_block(table_lines: list[str], *, max_rows: int = 3) -> str:
    """Keep header columns + top key rows from a Markdown table instead of dropping table data blindly."""
    rows = [line.strip() for line in table_lines if line.strip() and not _TABLE_DELIM_RE.match(line)]
    if not rows:
        return ""
    header = rows[0]
    body = rows[1:]
    kept = [header] + body[:max_rows]
    compact = " ; ".join(
        " | ".join(cell.strip()[:40] for cell in row.strip("|").split("|") if cell.strip())
        for row in kept
    )
    if len(body) > max_rows:
        compact += f"（共 {len(body)} 行，其余已折叠）"
    return f"[表格摘要] {compact}"


def _compact_code_block(code_lines: list[str]) -> str:
    """Keep function/command signatures from a fenced code block while folding long bodies."""
    non_empty = [line.strip() for line in code_lines if line.strip()]
    if not non_empty:
        return ""
    signatures = [
        line for line in non_empty
        if re.match(r"^(?:def |async def |class |function |const |export |SELECT |CREATE |curl |python |git )", line)
    ]
    picked = (signatures or non_empty)[:2]
    preview = " ; ".join(line[:80] for line in picked)
    return f"[代码片段] {preview}" + (" …" if len(non_empty) > len(picked) else "")


def compress_assistant(text: str, *, max_chars: int, strip_citations: bool = True) -> str:
    """Structurally compress a long assistant reply while preserving headings, conclusions, key table rows & code signatures."""
    clean = sanitize_historical_citations(text) if strip_citations else text
    clean = _escape_boundary_tags(clean.strip())
    if max_chars <= 0:
        return ""
    if len(clean) <= max_chars:
        return clean

    lines = clean.replace("\r\n", "\n").split("\n")
    extracted: list[str] = []
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue
        # Fenced code block
        if stripped.startswith(("```", "~~~")):
            fence_body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(("```", "~~~")):
                fence_body.append(lines[i])
                i += 1
            summary = _compact_code_block(fence_body)
            if summary:
                extracted.append(summary)
            i += 1
            continue
        # Markdown table block
        if "|" in stripped and i + 1 < len(lines) and _TABLE_DELIM_RE.match(lines[i + 1]):
            table_lines = [stripped, lines[i + 1]]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                table_lines.append(lines[i].strip())
                i += 1
            summary = _compact_table_block(table_lines, max_rows=3 if max_chars >= 800 else 2)
            if summary:
                extracted.append(summary)
            continue
        heading = _HEADING_RE.match(stripped)
        if heading:
            extracted.append(f"【{heading.group(1).strip()[:60]}】")
            i += 1
            continue
        bullet = _BULLET_RE.match(stripped)
        if bullet:
            extracted.append(f"- {bullet.group(1).strip()}")
            i += 1
            continue
        extracted.append(stripped)
        i += 1

    joined = "\n".join(extracted)
    if len(joined) <= max_chars:
        return joined

    # Head + tail preservation so both opening overview and closing takeaway survive.
    marker = "\n…[历史长回答已折叠]…\n"
    if max_chars <= len(marker) + 20:
        return joined[:max_chars]
    avail = max_chars - len(marker)
    head_len = int(avail * 0.72)
    tail_len = avail - head_len
    return joined[:head_len].rstrip() + marker + joined[-tail_len:].lstrip()


def _compress_user_history(text: str, *, max_chars: int) -> str:
    clean = _escape_boundary_tags(sanitize_historical_citations(text.strip()))
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 16:
        return clean[:max_chars]
    return clean[: max_chars - 9].rstrip() + "…[历史提问截断]"


def _build_warm_digest_detail(
    warm_turns: list[CompletedTurn],
    *,
    max_chars: int = MEMORY_WARM_BUDGET_CHARS,
) -> tuple[str, int]:
    """Compress earlier turns into a bounded structured digest, returning (text, included_turns)."""
    if not warm_turns or max_chars <= 0:
        return "", 0
    header = "<history_summary>\n较早对话摘要（仅作指代与偏好参考，非视频事实）：\n"
    footer = "\n</history_summary>"
    body_budget = max_chars - len(header) - len(footer)
    if body_budget < 48:
        return "", 0

    n = len(warm_turns)
    per_turn = max(28, body_budget // n)
    entries: list[str] = []
    used = 0
    included = 0
    for idx, turn in enumerate(warm_turns, 1):
        prefix = f"[{idx}] 问："
        mid = " 答："
        sep = 1 if entries else 0
        remaining_total = body_budget - used - sep
        slot = min(per_turn, remaining_total)
        if slot < len(prefix) + len(mid) + 12:
            break
        avail = slot - len(prefix) - len(mid)
        q_cap = min(max(12, int(avail * 0.35)), 180)
        q_text = _compress_user_history(turn.user, max_chars=q_cap)
        a_cap = max(8, avail - len(q_text))
        a_text = compress_assistant(turn.assistant, max_chars=a_cap, strip_citations=True)
        a_compact = " / ".join(line.strip() for line in a_text.splitlines() if line.strip())
        if len(a_compact) > a_cap:
            a_compact = a_compact[: max(1, a_cap - 1)] + "…"
        entry = f"{prefix}{q_text}{mid}{a_compact}"
        if used + sep + len(entry) > body_budget:
            break
        entries.append(entry)
        used += sep + len(entry)
        included += 1

    if not entries:
        return "", 0
    return f"{header}{chr(10).join(entries)}{footer}", included


def build_warm_digest(
    warm_turns: list[CompletedTurn],
    *,
    max_chars: int = MEMORY_WARM_BUDGET_CHARS,
) -> str:
    """Compress earlier turns (up to 7 turns / 14 messages) into a bounded structured digest."""
    digest, _ = _build_warm_digest_detail(warm_turns, max_chars=max_chars)
    return digest


def build_hot_window(
    hot_turns: list[CompletedTurn],
    *,
    max_chars: int = MEMORY_HOT_BUDGET_CHARS,
) -> list[CompletedTurn]:
    """Keep recent hot turns with soft caps and a unified hard character budget."""
    if not hot_turns or max_chars <= 0:
        return []

    count = len(hot_turns)
    # Soft caps per turn (most recent turn gets the largest allowance for immediate follow-ups).
    drafted: list[CompletedTurn] = []
    for idx, turn in enumerate(hot_turns):
        is_latest = idx == count - 1
        u_cap = 1_000 if is_latest else 600
        a_cap = 4_000 if is_latest else 1_400
        drafted.append(CompletedTurn(
            user=_compress_user_history(turn.user, max_chars=u_cap),
            assistant=compress_assistant(turn.assistant, max_chars=a_cap, strip_citations=True),
        ))

    def total_len(items: list[CompletedTurn]) -> int:
        return sum(len(t.user) + len(t.assistant) for t in items)

    if total_len(drafted) <= max_chars:
        return drafted

    # Progressive tightening when multiple hot turns still exceed hard budget:
    # 1) shrink older assistant replies first; 2) shrink latest assistant; 3) shrink user turns.
    scale_steps = [
        (0.6, 1.0, 1.0),
        (0.4, 0.7, 1.0),
        (0.3, 0.5, 0.7),
    ]
    for old_a_scale, last_a_scale, u_scale in scale_steps:
        tightened: list[CompletedTurn] = []
        for idx, turn in enumerate(drafted):
            is_latest = idx == count - 1
            u_lim = max(80, int(len(turn.user) * u_scale))
            a_lim = max(120, int(len(turn.assistant) * (last_a_scale if is_latest else old_a_scale)))
            tightened.append(CompletedTurn(
                user=_compress_user_history(turn.user, max_chars=u_lim),
                assistant=compress_assistant(turn.assistant, max_chars=a_lim, strip_citations=False),
            ))
        drafted = tightened
        if total_len(drafted) <= max_chars:
            return drafted

    # Final proportional guard so hard budget can NEVER be exceeded.
    cur_total = max(1, total_len(drafted))
    ratio = max_chars / cur_total
    final: list[CompletedTurn] = []
    for turn in drafted:
        u_lim = max(32, int(len(turn.user) * ratio))
        a_lim = max(48, int(len(turn.assistant) * ratio))
        final.append(CompletedTurn(
            user=_compress_user_history(turn.user, max_chars=u_lim),
            assistant=compress_assistant(turn.assistant, max_chars=a_lim, strip_citations=False),
        ))
    return final


def build_memory_messages(
    *,
    system_prompt: str,
    static_source_block: str,
    question: str,
    history: list[dict[str, Any]] | None,
    max_turns: int = MEMORY_MAX_TURNS,
    hot_turns: int = MEMORY_HOT_TURNS,
    hot_budget: int = MEMORY_HOT_BUDGET_CHARS,
    warm_budget: int = MEMORY_WARM_BUDGET_CHARS,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Build strictly alternating multi-turn messages with a byte-stable cacheable prefix.

    Layout:
      [0] user      : static_source_block (cacheable prefix anchor; index 0 in `messages`)
      [1] assistant : STATIC_ACK_TEXT
      [2..k]        : hot turns (warm_digest prepended to first hot user message to maintain role alternation)
      [last] user   : current question (if no hot turns, warm_digest prepended here)
    """
    turns = normalize_completed_turns(history, max_turns=max_turns)
    raw_history_chars = sum(len(t.user) + len(t.assistant) for t in turns)

    hot_raw = turns[-hot_turns:] if hot_turns > 0 else []
    warm_raw = turns[:-hot_turns] if hot_turns > 0 else turns

    warm_digest, warm_included = _build_warm_digest_detail(warm_raw, max_chars=warm_budget)
    hot_compressed = build_hot_window(hot_raw, max_chars=hot_budget)

    messages: list[dict[str, str]] = [
        {"role": "user", "content": static_source_block},
        {"role": "assistant", "content": STATIC_ACK_TEXT},
    ]

    clean_question = question.strip()
    if hot_compressed:
        for idx, turn in enumerate(hot_compressed):
            user_content = f"{warm_digest}\n\n{turn.user}" if (idx == 0 and warm_digest) else turn.user
            messages.append({"role": "user", "content": user_content})
            messages.append({"role": "assistant", "content": turn.assistant})
        messages.append({"role": "user", "content": clean_question})
    else:
        final_user = f"{warm_digest}\n\n{clean_question}" if warm_digest else clean_question
        messages.append({"role": "user", "content": final_user})

    sent_history_chars = len(warm_digest) + sum(len(t.user) + len(t.assistant) for t in hot_compressed)
    saved_chars = max(0, raw_history_chars - sent_history_chars)
    compression_ratio = round(saved_chars / raw_history_chars, 4) if raw_history_chars > 0 else 0.0
    prefix_hash = hashlib.sha256(f"{system_prompt}\n---\n{static_source_block}".encode("utf-8")).hexdigest()[:16]

    memory_diag: dict[str, Any] = {
        "window_limit": max_turns * 2,
        "window_messages": (len(hot_compressed) + warm_included) * 2,
        "hot_messages": len(hot_compressed) * 2,
        "warm_messages": warm_included * 2,
        "raw_history_chars": raw_history_chars,
        "sent_history_chars": sent_history_chars,
        "saved_chars": saved_chars,
        "compression_ratio": compression_ratio,
        "truncated": saved_chars > 0 or warm_included < len(warm_raw),
        "prefix_hash": prefix_hash,
    }
    return messages, memory_diag


def compress_history_for_retrieval(
    history: list[dict[str, Any]] | None,
    *,
    max_chars: int,
    max_turns: int = MEMORY_MAX_TURNS,
    hot_turns: int = MEMORY_HOT_TURNS,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Compress up to 20 messages (10 turns) to fit strictly inside single-video retrieval history budget."""
    turns = normalize_completed_turns(history, max_turns=max_turns)
    raw_chars = sum(len(t.user) + len(t.assistant) for t in turns)
    if not turns or max_chars < 64:
        return [], {
            "window_limit": max_turns * 2,
            "window_messages": 0,
            "hot_messages": 0,
            "warm_messages": 0,
            "raw_history_chars": raw_chars,
            "sent_history_chars": 0,
            "saved_chars": raw_chars,
            "compression_ratio": 1.0 if raw_chars > 0 else 0.0,
            "truncated": raw_chars > 0,
        }

    hot_raw = turns[-hot_turns:]
    warm_raw = turns[:-hot_turns]
    warm_budget = int(max_chars * 0.42) if (warm_raw and max_chars >= 420) else 0
    warm_digest, warm_included = _build_warm_digest_detail(warm_raw, max_chars=warm_budget) if warm_budget else ("", 0)
    sep_cost = 2 if warm_digest else 0
    hot_budget = max(0, max_chars - len(warm_digest) - sep_cost)

    # Ensure each kept hot turn has enough room (at least 64 chars/turn); drop oldest hot turns if budget is tiny.
    while len(hot_raw) > 1 and hot_budget < len(hot_raw) * 64:
        hot_raw = hot_raw[1:]
    hot_compressed = build_hot_window(hot_raw, max_chars=hot_budget) if hot_budget >= 40 else []

    flat: list[dict[str, str]] = []
    for idx, turn in enumerate(hot_compressed):
        user_text = f"{warm_digest}\n\n{turn.user}" if (idx == 0 and warm_digest) else turn.user
        flat.append({"role": "user", "content": user_text})
        flat.append({"role": "assistant", "content": turn.assistant})

    # Strict final budget assertion: trim oldest hot pair if rounding pushed slightly over max_chars.
    while flat and sum(len(m["content"]) for m in flat) > max_chars:
        if len(flat) > 2:
            flat = flat[2:]
            warm_included = 0
            hot_compressed = hot_compressed[1:]
        else:
            overflow = sum(len(m["content"]) for m in flat) - max_chars
            flat[-1]["content"] = flat[-1]["content"][: max(8, len(flat[-1]["content"]) - overflow)]
            break

    sent_chars = sum(len(m["content"]) for m in flat)
    saved_chars = max(0, raw_chars - sent_chars)
    return flat, {
        "window_limit": max_turns * 2,
        "window_messages": (len(hot_compressed) + warm_included) * 2,
        "hot_messages": len(hot_compressed) * 2,
        "warm_messages": warm_included * 2,
        "raw_history_chars": raw_chars,
        "sent_history_chars": sent_chars,
        "saved_chars": saved_chars,
        "compression_ratio": round(saved_chars / raw_chars, 4) if raw_chars > 0 else 0.0,
        "truncated": saved_chars > 0 or (len(hot_compressed) + warm_included) < len(turns),
    }
