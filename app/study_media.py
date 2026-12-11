from __future__ import annotations

import io
import json
import math
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zipfile import ZIP_DEFLATED, ZipFile

from app.adapters.audio import resolve_ffmpeg
from app.errors import WorkflowError
from app.schemas import TaskRecord
from app.study import COMMENT_KINDS, StudyDocument, bilingual_cues
from app.subtitles import render_subtitles


def capture_frame(video_path: Path, start: float) -> bytes:
    # FFmpeg's timestamp-to-JPEG flow is adapted from BiliNote (MIT).
    command = [
        resolve_ffmpeg(), "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-i", str(video_path),
        "-map", "0:v:0", "-frames:v", "1", "-vf", "scale='min(768,iw)':-2",
        "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1",
    ]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=22, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise WorkflowError("截图失败，请确认服务器可以使用 FFmpeg，并在稍后重试。") from None
    data = completed.stdout
    if completed.returncode or not data.startswith(b"\xff\xd8") or len(data) > 480_000:
        raise WorkflowError("这个位置无法截取有效画面，请选择其他时间片段。")
    return data


def time_label(seconds: float) -> str:
    total, millis = divmod(round(seconds * 1000), 1000)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    label = f"{hours:d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"
    return label + (f".{millis:03d}".rstrip("0") if millis else "")


def _external_link(url: str, seconds: float | None = None) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return ""
    host = parsed.hostname
    if seconds is not None and host in {"www.bilibili.com", "bilibili.com", "www.youtube.com", "youtube.com", "youtu.be"}:
        query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "t"]
        query.append(("t", str(math.floor(seconds))))
        parsed = parsed._replace(query=urlencode(query))
    return quote(urlunsplit(parsed), safe=":/?&=#%+;,@[]~")


def _anchor(url: str, seconds: float) -> str:
    destination = _external_link(url, seconds)
    label = time_label(seconds)
    return f"[{label}]({destination})" if destination else label


def _inline(text: str) -> str:
    text = " ".join(text.splitlines()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\]#|])", r"\\\1", text)


def _quote(text: str) -> list[str]:
    return ["> " + _inline(line) for line in text.splitlines()]


def bilingual_markdown(document: StudyDocument, translations: dict[int, str], language: str) -> str:
    translated = [row for row in document.blocks if row.id in translations]
    language_name = "简体中文" if language == "zh" else "英语"
    lines = [f"# 原文与{language_name}对照", "", f"已保存 {len(translated)} / {len(document.blocks)} 段", ""]
    for row in translated:
        location = time_label(row.start) if row.start is not None else f"原文片段 {row.id}"
        lines.extend([f"### {location}", "", *_quote(row.text), "", *_quote(translations[row.id]), ""])
    return "\n".join(lines)


def obsidian_archive(task: TaskRecord, document: StudyDocument, chapters: list[dict],
                     frames: list[tuple[dict, bytes]], translations: dict[str, dict[int, str]],
                     report: dict | None) -> bytes:
    """Export a note with the source, saved study materials and relative attachments."""
    assert task.result is not None
    result = task.result
    title = result.title or result.media.title or task.request.label or "视频笔记"
    url = result.media.source_url
    # The YAML fields and relative assets follow BiliSum's MIT export format.
    note = [
        "---", f"title: {json.dumps(title, ensure_ascii=False)}",
        f"source: {json.dumps(_external_link(url), ensure_ascii=False)}",
        f"created: {task.created_at.date().isoformat()}", "---", "",
        "# " + _inline(title), "",
    ]
    if destination := _external_link(url):
        note.extend([f"[查看原片]({destination})", ""])
    files = {}
    if chapters:
        note.extend(["## 章节", ""])
        for row in chapters:
            location = _anchor(url, row["start"]) if row["start"] is not None else f"原文片段 {row['id']}"
            note.append(f"- {location} {_inline(row['title'])}")
            if row["summary"]:
                note.append("  - " + _inline(row["summary"]))
            if row["excerpt"]:
                note.append("  - 原文节选：" + _inline(row["excerpt"]))
        note.append("")
    if result.output.strip() and result.mode != "transcript":
        note.extend(["## 分析", "", result.output.strip(), ""])
    if frames:
        note.extend(["## 截图笔记", ""])
        for frame, _ in frames:
            note.extend([f"### {_anchor(url, frame['start'])}", "",
                         f"![视频截图](assets/frame-{frame['id']}.jpg)", ""])
            if frame["note"]:
                note.extend([*_quote(frame["note"]), ""])
            if frame["text"]:
                note.extend([*_quote(frame["text"]), ""])
    if any(translations.values()):
        note.extend(["## 双语字幕", ""])
        for language, saved in translations.items():
            if not saved:
                continue
            label = "简体中文" if language == "zh" else "英语"
            markdown = f"subtitles/{language}.md"
            files[markdown] = bilingual_markdown(document, saved, language)
            note.append(f"- [{label}对照]({markdown})，保存了 {len(saved)} / {len(document.blocks)} 段")
            if cues := list(bilingual_cues(document, saved)):
                srt = f"subtitles/{language}.srt"
                files[srt] = render_subtitles(cues, "srt")
                note.append(f"  - [双语 SRT]({srt})，包含 {len(cues)} 条完整字幕")
        note.append("")
    if report:
        note.extend(["## 评论观点", "", f"样本 {report['sample_size']} 条。{_inline(report['scope'])}", ""])
        sources = {row["id"]: row for row in report["sources"]}
        excerpts = {row["id"]: row for row in report.get("transcript_sources", [])}
        for finding in report["findings"]:
            kind = COMMENT_KINDS.get(finding.get("kind"), "")
            summary = _inline(finding["summary"])
            note.extend(["### " + _inline(finding["topic"]), "", f"{kind} · {summary}" if kind else summary, ""])
            for key in finding["source_ids"]:
                if row := sources.get(key):
                    author = _inline(row["author"] or "观众")
                    note.extend([f"{key} · {author} · 赞 {row['likes']} · 评论 ID {_inline(row['comment_id'])}", "",
                                 *_quote(row["content"] + ("…" if row.get("truncated") else "")), ""])
            for key in finding.get("transcript_ids", []):
                if row := excerpts.get(key):
                    location = _anchor(url, row["start"]) if row["start"] is not None else f"片段 {key}"
                    note.extend([f"视频原文 · {location}", "", *_quote(row["text"]), ""])
    if result.transcript.strip():
        note.extend(["## 原文", "", result.transcript.rstrip(), ""])
    archive = io.BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        bundle.writestr("note.md", "\n".join(note))
        for name, content in files.items():
            bundle.writestr(name, content)
        for frame, image in frames:
            bundle.writestr(f"assets/frame-{frame['id']}.jpg", image)
    return archive.getvalue()
