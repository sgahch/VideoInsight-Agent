from __future__ import annotations

import io
import json
import math
import subprocess
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zipfile import ZIP_DEFLATED, ZipFile

from app.adapters.audio import resolve_ffmpeg
from app.errors import WorkflowError
from app.schemas import TaskRecord
from app.study import StudyBlock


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
    total = math.floor(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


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


def obsidian_archive(task: TaskRecord, chapters: list[dict], frames: list[tuple[StudyBlock, bytes]]) -> bytes:
    """Export one note and its relative image attachments."""
    assert task.result is not None
    result = task.result
    title = result.title or result.media.title or task.request.label or "视频笔记"
    url = result.media.source_url
    # The YAML fields and relative assets follow BiliSum's MIT export format.
    note = [
        "---", f"title: {json.dumps(title, ensure_ascii=False)}",
        f"source: {json.dumps(_external_link(url), ensure_ascii=False)}",
        f"created: {task.created_at.date().isoformat()}", "---", "",
        "# " + " ".join(title.splitlines()), "",
    ]
    if destination := _external_link(url):
        note.extend([f"[查看原片]({destination})", ""])
    if chapters:
        note.extend(["## 章节", ""])
        for row in chapters:
            location = _anchor(url, row["start"])
            title_line = " ".join(row["title"].splitlines())
            note.append(f"- {location} {title_line}")
        note.append("")
    if result.output.strip() and result.mode != "transcript":
        note.extend(["## 分析", "", result.output.strip(), ""])
    if frames:
        note.extend(["## 视频截图", ""])
        for block, _ in frames:
            assert block.start is not None
            note.extend([f"### {_anchor(url, block.start)}", "",
                         f"![视频截图](assets/frame-{block.id}.jpg)", "", block.text, ""])
    if result.transcript.strip():
        note.extend(["## 原文", "", result.transcript.rstrip(), ""])
    archive = io.BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        bundle.writestr("note.md", "\n".join(note))
        for block, image in frames:
            bundle.writestr(f"assets/frame-{block.id}.jpg", image)
    return archive.getvalue()
