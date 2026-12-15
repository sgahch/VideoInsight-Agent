"""Source-linked revision cards. Upstream versions and MIT notices in THIRD_PARTY_NOTICES.md."""
from __future__ import annotations

import hashlib
import html
import io
import itertools
import json
import re
import sqlite3
import time
import zipfile
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from app.errors import WorkflowError
from app.study import Completion, StudyDocument, _model_rows, _spread
from app.study_media import time_label

LIMIT = 300
Grade = Literal["again", "hard", "good", "easy"]


def now_seconds() -> int:
    return int(time.time())


def schedule(card: dict, grade: Grade, now: int) -> dict:
    """Port of YT-StudyFlow src/features/revision/sm2.ts. Timestamps here use seconds."""
    quality = {"again": 0, "hard": 3, "good": 4, "easy": 5}[grade]
    repetitions = 0 if quality < 3 else card["repetitions"] + 1
    ease = card["ease"]
    if repetitions <= 1:
        days = 1
    elif repetitions == 2:
        days = 6
    else:
        days = int(card["days"] * ease + 0.5)
    delta = 0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02)
    return {**card, "ease": min(2.8, max(1.3, ease + delta)), "days": days,
            "repetitions": repetitions, "next_review": now + days * 86400}


def keyword_cards(document: StudyDocument, keyword: str):
    term = keyword.strip()
    if not term:
        raise WorkflowError("请输入要挖空的关键词。")
    pattern = re.compile(re.escape(term), re.IGNORECASE)
    for block in document.blocks:
        match = pattern.search(block.text)
        if match and pattern.sub("", block.text).strip(" \n。，！？,.!?"):
            yield block.id, pattern.sub("____", block.text), match.group()


def ai_cards(document: StudyDocument, complete: Completion | None):
    if not document.blocks:
        raise WorkflowError("这份任务没有可用的原文。")
    # Sample across the entire video and keep the exact text seen by the model.
    excerpts = {b.id: b.text[:300] for b in _spread(document.blocks, 24)}
    if complete is None:
        return [(key, f"示例题 · 片段 {key} 说了什么？", text) for key, text in list(excerpts.items())[:4]]
    rows = _model_rows(
        complete,
        '从原文节选中挑选最多 10 个值得复习的知识点。每个问题只考一个事实，问题独立可读且不泄露答案。'
        '回答必须逐字摘录对应片段中的连续原文。每个片段最多一题。'
        '只返回 {"cards":[{"id":片段整数编号,"front":"问题","back":"原文答案"}]}。'
        '\n原文节选：\n' + json.dumps([{"id": k, "text": v} for k, v in excerpts.items()], ensure_ascii=False),
        "cards",
    )
    accepted = {}
    for row in rows:
        key, front, back = row.get("id"), row.get("front"), row.get("back")
        if type(key) is not int or key not in excerpts or key in accepted:
            continue
        if not isinstance(front, str) or not isinstance(back, str):
            continue
        front, back = front.strip(), back.strip()
        if 0 < len(front) <= 300 and back and back in excerpts[key] and back not in front:
            accepted[key] = (key, front, back)
            if len(accepted) == 10:
                break
    return list(accepted.values())


def merge(cards: list, candidates, source: str) -> tuple[int, int, bool]:
    """Skip existing notes without resetting their schedule, including repeats in a batch."""
    seen = {card["id"] for card in cards}
    added = skipped = 0
    for key, front, back in candidates:
        pair = [" ".join(s.split()).casefold() for s in (front, back)]
        identity = hashlib.sha256(json.dumps(pair, ensure_ascii=False).encode()).hexdigest()[:24]
        if identity in seen:
            skipped += 1
            continue
        if len(cards) >= LIMIT:
            return added, skipped, True
        seen.add(identity)
        cards.append({"id": identity, "block_id": key, "source": source, "front": front,
                      "back": back, "ease": 2.5, "days": 0, "repetitions": 0, "next_review": 0})
        added += 1
    return added, skipped, False


def describe(cards: list, document: StudyDocument) -> dict:
    now = now_seconds()
    return {"limit": LIMIT, "cards": [
        {**c, "due": c["next_review"] <= now, "block": asdict(document.blocks[c["block_id"] - 1])}
        for c in cards
    ]}


# Adapted from ClipLingo core/pack_apkg.py. IDs remain stable across exports.
def generate_model_id(name: str) -> int:
    hash_val = hashlib.md5(name.encode(), usedforsecurity=False).digest()
    return int.from_bytes(hash_val[:4], "big") & 0x7FFFFFFF


def _field(text: str) -> str:
    # Anki interprets bracketed audio/LaTeX directives even in otherwise escaped HTML.
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", " ", text)
    return html.escape(text).replace("[", "&#91;").replace("\n", "<br>")


def _database_bytes(db: sqlite3.Connection) -> bytes:
    if hasattr(db, "serialize"):
        return db.serialize()
    # Some Python builds link against SQLite without the serialization API.
    with TemporaryDirectory(prefix="vi-cards-") as folder:
        path = Path(folder) / "collection.anki2"
        with closing(sqlite3.connect(path)) as target:
            db.backup(target)
        return path.read_bytes()


def anki_package(task_id: str, title: str, cards: list, document: StudyDocument) -> bytes:
    import genanki

    model_name = "VideoInsight Review v1"
    model = genanki.Model(
        generate_model_id(model_name), model_name,
        fields=[{"name": name} for name in ("Question", "Answer", "Source", "Position")],
        templates=[{"name": "复习", "qfmt": "{{Question}}",
                    "afmt": "{{FrontSide}}<hr id=answer>{{Answer}}"
                            "<div class=source>{{Position}}<br>{{Source}}</div>"}],
        css=".card{font:22px/1.6 sans-serif;text-align:left}.source{margin-top:2em;font-size:16px;opacity:.75}",
    )
    label = re.sub(r"[:<>\[\]\x00-\x1f]", " ", title).strip()[:80] or "未命名"
    deck = genanki.Deck(generate_model_id("VideoInsight:" + task_id), f"VideoInsight::{label} · {task_id[:8]}")
    for card in cards:
        block = document.blocks[card["block_id"] - 1]
        position = time_label(block.start) if block.start is not None else f"片段 {block.id}"
        note = genanki.Note(model=model, guid=genanki.guid_for(task_id, document.version, card["id"]),
                            fields=[_field(v) for v in (card["front"], card["back"], block.text, position)])
        deck.add_note(note)

    # genanki 0.13.1 write_to_file leaves a temporary DB behind. Keep private text in memory.
    output = io.BytesIO()
    with closing(sqlite3.connect(":memory:")) as db, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        now = time.time()
        genanki.Package(deck).write_to_db(db.cursor(), now, itertools.count(int(now * 1000)))
        db.commit()
        archive.writestr("collection.anki2", _database_bytes(db))
        archive.writestr("media", "{}")
    return output.getvalue()
