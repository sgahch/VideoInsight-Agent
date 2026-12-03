from __future__ import annotations

import io
import json
import subprocess
import zipfile
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import main
from app.adapters.audio import resolve_ffmpeg
from app.schemas import AnalysisResult, AnalyzeRequest, CommentItem, MediaInfo, TranscriptSegment
from app.study import StudyBlock, StudyDocument, make_chapters
from app.task_store import SQLiteTaskStore


def test_long_transcript_chapters_map_prompt_indexes_back_to_original_cues():
    blocks = [StudyBlock((index + 1) * 3, index, f"原文第{index + 1}段", index * 20, index * 20 + 4)
              for index in range(60)]
    by_start = {block.start: block for block in blocks}

    def completion(prompt):
        candidates = json.loads(prompt.split("原文节选：\n", 1)[1])
        assert [candidate["id"] for candidate in candidates] == list(range(1, 37))
        assert candidates[0]["text"].startswith(blocks[0].text)
        return json.dumps({"chapters": [
            {"id": candidate["id"], "title": str(by_start[candidate["start_seconds"]].id)}
            for candidate in (candidates[0], candidates[15], candidates[-1])
        ]})

    chapters = make_chapters(StudyDocument("test", blocks), completion)
    assert len(chapters) == 3 and chapters[-1]["start"] == blocks[-1].start
    assert all(chapter["id"] == int(chapter["title"]) == by_start[chapter["start"]].id
               and chapter["paragraph"] == by_start[chapter["start"]].paragraph for chapter in chapters)


@pytest.fixture
def study_env(monkeypatch, tmp_path):
    config = replace(main.settings, db_path=tmp_path / "db" / "tasks.db", tmp_dir=tmp_path / "tmp",
                     results_dir=tmp_path / "results", media_dir=tmp_path / "media", mock_mode=True)
    store = SQLiteTaskStore(config.db_path)
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(main, "task_store", store)
    client = TestClient(main.app, headers={"X-Client-Id": "alice"})
    try:
        yield client, store, config
    finally:
        client.close()


def seed_task(store, *, owner="alice", title="讲座", texts=("课程用了文件指纹。", "随后讲到缓存。"),
              plain=False, path=None, comments=None):
    url = "https://www.bilibili.com/video/BV1fZPQzuERu?p=2"
    task = store.create(AnalyzeRequest(url=url, use_mock=True, client_id=owner))
    segments = [] if plain else [TranscriptSegment(start=round(0.24 + i, 2), end=round(0.89 + i, 2), text=text)
                                  for i, text in enumerate(texts)]
    store.set_succeeded(task.task_id, AnalysisResult(
        mode="summary", transcript="\n".join(texts), segments=segments, output="## 要点\n- 文件指纹",
        media=MediaInfo(title=title, source_url=url, audio_path=str(path) if path else None),
        comments=comments, diagnostics={"asr_timestamps": not plain},
    ))
    return task.task_id


def test_chapters_persist_honest_anchors_and_are_task_owned(study_env):
    client, store, _ = study_env
    task_id = seed_task(store)
    url = f"/tasks/{task_id}/study"
    empty = client.get(url)
    assert empty.headers["cache-control"] == "private, no-store"
    assert empty.json()["chapters"] == []
    chapters = client.post(url + "/chapters").json()["chapters"]
    assert chapters[0]["start"] == 0.24 and chapters[0]["paragraph"] == 0
    assert client.get(url).json()["chapters"] == chapters
    assert client.post(url + "/chapters", headers={"X-Client-Id": "bob"}).status_code == 404


def test_untimed_transcript_can_generate_chapters_with_exact_text_offsets(study_env):
    client, store, _ = study_env
    transcript = " ".join(f"Section number {index} explains file fingerprints and cached metadata." for index in range(28))
    task_id = seed_task(store, texts=(transcript,), plain=True)
    url = f"/tasks/{task_id}/study"
    assert client.get(url).json()["can_chapter"] is True
    response = client.post(url + "/chapters")
    assert response.status_code == 200, response.text
    chapters = response.json()["chapters"]
    assert len(chapters) >= 3
    assert all(chapter["start"] is None and chapter["paragraph"] == 0 for chapter in chapters)
    assert chapters[-1]["offset"] > chapters[0]["offset"]
    assert transcript[chapters[-1]["offset"]:].startswith(chapters[-1]["anchor_text"])
    assert client.get(url + "/obsidian").status_code == 200


def test_subtitle_translation_aligns_and_caches_each_language(study_env):
    client, store, _ = study_env
    task_id = seed_task(store)
    url = f"/tasks/{task_id}/study/translation"
    first = client.get(url, params={"language": "en"}).json()
    assert first["rows"][0]["translation"] is None
    translated = client.post(url, json={"language": "en", "page": 1}).json()
    assert translated["rows"][0]["translation"]
    assert translated["rows"][0]["start"] == 0.24
    assert translated["rows"][0]["text"] == "课程用了文件指纹。"
    assert client.get(url, params={"language": "en"}).json() == translated
    assert client.get(url, params={"language": "zh"}).json()["rows"][0]["translation"] is None


def test_screenshot_uses_owned_video_and_exports_with_relative_path(study_env):
    client, store, cfg = study_env
    task_id = seed_task(store)
    media = cfg.media_dir / task_id / "sample.mp4"
    media.parent.mkdir(parents=True)
    subprocess.run([resolve_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=160x90:d=3",
                    "-c:v", "mpeg4", "-y", str(media)], capture_output=True, check=True, timeout=12)
    result = store.get(task_id).result
    result.media.audio_path = str(media)
    store.set_succeeded(task_id, result)
    url = f"/tasks/{task_id}/study"
    created = client.post(url + "/frames", json={"block_id": 1})
    assert created.status_code == 200, created.text
    frame = created.json()["frames"][0]
    assert frame["start"] == 0.24
    image = client.get(frame["url"])
    assert image.headers["Content-Type"] == "image/jpeg"
    assert image.content.startswith(b"\xff\xd8")
    assert client.get(frame["url"], headers={"X-Client-Id": "bob"}).status_code == 404
    exported = client.get(url + "/obsidian")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        note = archive.read("note.md").decode()
        assert "?p=2" in note
        assert "assets/frame-1.jpg" in note
        assert archive.read("assets/frame-1.jpg") == image.content
    assert client.delete(f"/tasks/{task_id}").status_code == 204
    assert client.get(frame["url"]).status_code == 404


def test_media_without_transcript_timestamps_can_capture_the_requested_frame(study_env):
    client, store, cfg = study_env
    task_id = seed_task(store, plain=True)
    media = cfg.tmp_dir / task_id / "untimed.mp4"
    media.parent.mkdir(parents=True)
    subprocess.run([resolve_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x90:d=3",
                    "-c:v", "mpeg4", "-y", str(media)], capture_output=True, check=True, timeout=12)
    result = store.get(task_id).result
    result.media.audio_path = str(media)
    store.set_succeeded(task_id, result)
    url = f"/tasks/{task_id}/study"
    assert client.get(url).json()["can_capture"] is True
    response = client.post(url + "/frames", json={"seconds": 1.25})
    assert response.status_code == 200, response.text
    frame = response.json()["frames"][0]
    assert frame["start"] == 1.25
    assert client.get(frame["url"]).content.startswith(b"\xff\xd8")
    assert client.get(frame["url"], headers={"X-Client-Id": "bob"}).status_code == 404
    assert client.post(url + "/frames", json={"seconds": 1.25}).json()["frames"] == [frame]
    with zipfile.ZipFile(io.BytesIO(client.get(url + "/obsidian").content)) as archive:
        assert len([name for name in archive.namelist() if name.startswith("assets/")]) == 1


def test_search_matches_own_historical_content_with_timestamps_and_paginates(study_env):
    client, store, _ = study_env
    plain = seed_task(store, texts=("另一期聊指纹。",), plain=True)
    timed = seed_task(store, texts=("课程用了文件指纹。",))
    seed_task(store, owner="bob", texts=("只属于另一账号的指纹。",))
    url = "/library/transcript-search"
    page = client.get(url, params={"q": "指纹", "limit": 1}).json()
    assert len(page["items"]) == 1
    second = client.get(url, params={"q": "指纹", "offset": page["next_offset"]}).json()
    hits = {item["task_id"]: item for item in [*page["items"], *second["items"]]}
    assert set(hits) == {plain, timed}
    assert hits[timed]["start"] == 0.24 and hits[plain]["start"] is None
    assert client.delete(f"/tasks/{timed}").status_code == 204
    assert [item["task_id"] for item in client.get(url, params={"q": "指纹"}).json()["items"]] == [plain]


def test_comment_report_returns_only_sampled_originals(study_env):
    client, store, _ = study_env
    task_id = seed_task(store, comments=[
        CommentItem(comment_id="example-1", content="示例讲解得很清楚。", like_count=8),
        CommentItem(comment_id="example-2", content="缺少缓存失效场景的示例。"),
    ])
    url = f"/tasks/{task_id}/study"
    report = client.post(url + "/comment-report").json()["comment_report"]
    sources = {source["id"]: source for source in report["sources"]}
    assert report["sample_size"] == 2
    assert sources[report["findings"][0]["source_ids"][0]]["content"] == "示例讲解得很清楚。"
    assert client.get(url, headers={"X-Client-Id": "bob"}).status_code == 404


def test_comment_status_counts_all_saved_text_comments(study_env):
    client, store, _ = study_env
    comments = [CommentItem(comment_id=str(index), content=f"评论 {index}") for index in range(20)]
    comments[0].sub_comments = [CommentItem(comment_id="reply", content="一条回复"), comments[1]]
    comments.append(CommentItem(comment_id="empty"))
    task_id = seed_task(store, comments=comments)
    source = client.get(f"/tasks/{task_id}/study/comment-source").json()
    assert source == {"status": "available", "total": 21, "message": ""}


def test_model_cannot_create_a_chapter_at_an_unsupplied_time(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    task_id = seed_task(store)
    reply = '{"chapters":[{"id":999,"title":"未知"}, {"id":2,"title":"缓存","start":900}]}'
    monkeypatch.setattr(study_api, "_completion", lambda *args: lambda prompt: reply)
    response = client.post(f"/tasks/{task_id}/study/chapters")
    assert response.status_code == 200, response.text
    assert response.json()["chapters"] == [
        {"id": 2, "paragraph": 1, "start": 1.24, "end": 1.89, "title": "缓存", "summary": ""},
    ]


def test_translation_rejects_a_model_batch_without_matching_ids(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    task_id = seed_task(store)
    reply = '{"translations":[{"id":99,"text":"Unrelated"}]}'
    monkeypatch.setattr(study_api, "_completion", lambda *args: lambda prompt: reply)
    url = f"/tasks/{task_id}/study/translation"
    assert client.post(url, json={"language": "en"}).status_code == 422
    assert all(row["translation"] is None for row in client.get(url).json()["rows"])


def test_translation_keeps_valid_rows_and_retries_only_missing_rows(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    task_id = seed_task(store)
    url = f"/tasks/{task_id}/study/translation"
    sent = []

    def completion(prompt):
        batch = json.loads(prompt.split("字幕片段：\n", 1)[1])
        sent.append([int(row["id"]) for row in batch])
        if len(sent) == 1:
            return 'Draft follows {"translations":[{"id":"1","text":"First"},{"id":99,"text":"Wrong"}]}'
        return '{"translations":[{"id":"2","text":"Second"}]}'

    monkeypatch.setattr(study_api, "_completion", lambda *args: completion)
    partial = client.post(url, json={"language": "en"})
    assert partial.status_code == 200, partial.text
    assert partial.json()["remaining"] == 1
    assert [row["translation"] for row in client.get(url).json()["rows"]] == ["First", None]
    complete = client.post(url, json={"language": "en"}).json()
    assert complete["remaining"] == 0
    assert [row["translation"] for row in complete["rows"]] == ["First", "Second"]
    assert sent == [[1, 2], [2]]


def test_comment_status_reports_platform_verification_before_generation(study_env, monkeypatch):
    from app import study_api

    client, store, cfg = study_env
    monkeypatch.setattr(main, "settings", replace(cfg, comment_crawler_url="http://comments.internal"))
    task_id = seed_task(store, plain=True)
    job_id = "a" * 32
    result = store.get(task_id).result
    result.diagnostics["comment_job_id"] = job_id
    store.set_succeeded(task_id, result)

    def upstream(method, path, *, config, params):
        assert method == "GET" and path == f"/jobs/{job_id}"
        assert params["owner"] == "alice"
        return {"status": "blocked", "total": 0, "message": "抖音要求人机验证，请在抖音核验账号后重试。"}

    monkeypatch.setattr(study_api.comments_api, "service_request", upstream)
    data = client.get(f"/tasks/{task_id}/study/comment-source").json()
    assert data["status"] == "blocked" and data["total"] == 0
    assert "核验" in data["message"]
