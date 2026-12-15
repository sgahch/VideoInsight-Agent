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
from app.study import StudyBlock, StudyDocument, make_chapters, sample_comments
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


def test_study_opens_with_a_complete_source_outline_without_calling_the_model(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    texts = [f"原文主题{i}。这一段解释文件指纹和缓存如何配合。" for i in range(14)]
    task_id = seed_task(store, texts=texts, plain=True)

    def unavailable(*args):
        pytest.fail("浏览原文目录时不应调用模型")

    monkeypatch.setattr(study_api, "_completion", unavailable)
    data = client.get(f"/tasks/{task_id}/study").json()
    guide = data["chapter_guide"]
    assert data["chapters"] == [] and data["chapter_kind"] == "source"
    assert len(guide) >= 2 and guide[0]["paragraph"] == 0
    assert guide[-1]["last_paragraph"] == len(texts) - 1
    assert all(row["anchor_text"] in texts[row["paragraph"]] for row in guide)
    assert all(row["start"] is None and row["range_end"] is None for row in guide)
    assert all(left["last_paragraph"] + 1 == right["paragraph"] for left, right in zip(guide, guide[1:]))


def test_saved_chapter_guide_exposes_real_range_and_an_excerpt(study_env):
    client, store, _ = study_env
    task_id = seed_task(store, texts=("开场介绍", "讨论文件指纹", "比较缓存策略", "小结", "行动建议"))
    url = f"/tasks/{task_id}/study"
    response = client.post(url + "/chapters").json()
    assert response["chapter_kind"] == "sample"
    guide = response["chapter_guide"]
    assert guide[0]["start"] == 0.24
    assert guide[-1]["range_end"] == 4.89
    assert "行动建议" in guide[-1]["excerpt"]
    assert client.get(url).json()["chapter_guide"] == guide


def test_default_chapters_follow_nearby_topic_changes_instead_of_splitting_them(study_env):
    client, store, _ = study_env
    topics = ("拆分上传任务", "核对文件指纹", "恢复中断进度")
    texts = [f"{topic}。原文步骤 {n}。" for topic, count in zip(topics, (7, 7, 5)) for n in range(count)]
    task_id = seed_task(store, texts=texts, plain=True)
    guide = client.get(f"/tasks/{task_id}/study").json()["chapter_guide"]
    assert [(row["title"], row["paragraph"]) for row in guide] == list(zip(topics, (0, 7, 14)))


def test_translation_progress_resumes_incomplete_pages_and_downloads_saved_cues(study_env):
    client, store, _ = study_env
    texts = tuple(f"文件指纹原文片段 {i}" for i in range(20))
    task_id = seed_task(store, texts=texts)
    url = f"/tasks/{task_id}/study/translation"
    assert client.get(url + "/download").status_code == 409
    partial = client.post(url, json={"language": "en", "page": 2}).json()
    assert partial["progress"] == {"translated": 2, "total": 20, "next_page": 1, "timed": True}
    assert client.get(url).json()["progress"] == partial["progress"]
    for _ in range(5):
        page = client.post(url, json={"language": "en", "page": 1}).json()
    assert page["progress"] == {"translated": 20, "total": 20, "next_page": None, "timed": True}
    assert client.get(url, params={"language": "zh"}).json()["progress"]["translated"] == 0
    downloaded = client.get(url + "/download?language=en")
    assert downloaded.status_code == 200 and "attachment" in downloaded.headers["content-disposition"]
    assert "00:00:00,240 --> 00:00:00,890" in downloaded.text
    assert downloaded.text.count(" --> ") == len(texts)
    assert "示例译文（en） 文件指纹原文片段 19" in downloaded.text
    assert client.get(url + "/download", headers={"X-Client-Id": "bob"}).status_code == 404


def test_subtitle_download_only_includes_complete_cues_and_plain_export_is_readable(study_env):
    client, store, _ = study_env
    task_id = seed_task(store, texts=("甲" * 2100, "完整句子"))
    url = f"/tasks/{task_id}/study/translation"
    client.post(url, json={"language": "en", "page": 1})
    assert client.get(url + "/download").status_code == 409
    for _ in range(3):
        client.post(url, json={"language": "en", "page": 1})
    srt = client.get(url + "/download").text
    assert srt.count(" --> ") == 2 and "完整句子" in srt

    task_id = seed_task(store, texts=("一行没有时间的原文",), plain=True)
    url = f"/tasks/{task_id}/study/translation"
    client.post(url, json={"language": "en", "page": 1})
    result = client.get(url + "/download")
    assert result.headers["content-disposition"].endswith('.md"')
    assert "一行没有时间的原文" in result.text and " --> " not in result.text


def test_subtitle_download_skips_cues_that_collapse_at_millisecond_precision(study_env):
    client, store, _ = study_env
    task_id = seed_task(store)
    result = store.get(task_id).result
    result.segments[0].start = 1.0001
    result.segments[0].end = 1.0004
    store.set_succeeded(task_id, result)
    url = f"/tasks/{task_id}/study/translation"
    client.post(url, json={"language": "en"})
    export = client.get(url + "/download")
    assert export.status_code == 200 and export.text.count(" --> ") == 1
    assert "随后讲到缓存。" in export.text


def test_comment_sample_sorts_actual_dates_across_timestamp_formats():
    rows = [
        CommentItem(comment_id="high", content="热门", like_count=9),
        CommentItem(comment_id="second", content="热门补充", like_count=8),
        CommentItem(comment_id="milliseconds", content="旧评论", create_time="999000000000"),
        CommentItem(comment_id="seconds", content="更近的评论", create_time="1765000000"),
        CommentItem(comment_id="iso", content="最新的评论", create_time="2026-12-10T00:00:00Z"),
    ]
    assert sample_comments(rows, maximum=4)[2]["comment_id"] == "iso"


def test_frame_notes_can_be_edited_and_exported_and_delete_removes_the_image(study_env):
    client, store, cfg = study_env
    task_id = seed_task(store)
    video = cfg.media_dir / task_id / "sample.mp4"
    video.parent.mkdir(parents=True)
    subprocess.run([resolve_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=128x72:d=2",
                    "-c:v", "mpeg4", "-y", str(video)], capture_output=True, check=True, timeout=12)
    result = store.get(task_id).result
    result.media.audio_path = str(video)
    store.set_succeeded(task_id, result)
    url = f"/tasks/{task_id}/study"
    saved = client.post(url + "/frames", json={"seconds": 0.55, "note": "草稿"}).json()["frames"][0]
    assert saved["note"] == "草稿"
    assert saved["paragraph"] == 0 and saved["text"] == "课程用了文件指纹。"
    frame_url = saved["url"]
    assert client.patch(frame_url, json={"note": "别人的修改"}, headers={"X-Client-Id": "bob"}).status_code == 404
    updated = client.patch(frame_url, json={"note": "图中有两个关键步骤。\n第二步是复核。"})
    assert updated.status_code == 200, updated.text
    assert client.get(url).json()["frames"] == updated.json()["frames"]
    retry = client.post(url + "/frames", json={"seconds": 0.55, "note": "草稿"})
    assert retry.json()["frames"] == updated.json()["frames"]
    with zipfile.ZipFile(io.BytesIO(client.get(url + "/obsidian").content)) as archive:
        note = archive.read("note.md").decode()
        assert "图中有两个关键步骤。" in note and "第二步是复核。" in note
        assert archive.read("assets/frame-t-550.jpg").startswith(b"\xff\xd8")
    assert client.delete(frame_url, headers={"X-Client-Id": "bob"}).status_code == 404
    assert client.delete(frame_url).json()["frames"] == []
    assert client.get(frame_url).status_code == 404
    assert client.patch(frame_url, json={"note": "已删除"}).status_code == 404


def test_comment_findings_link_exact_source_and_a_failed_refresh_keeps_report(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    task_id = seed_task(store, comments=[CommentItem(comment_id="question-1", content="缓存什么时候失效？")])
    url = f"/tasks/{task_id}/study"

    def complete(prompt):
        return json.dumps({"findings": [{
            "topic": "失效场景", "summary": "观众希望了解缓存何时失效。",
            "kind": "question", "source_ids": ["C1", "C99"], "transcript_ids": [2, 999],
        }]})

    monkeypatch.setattr(study_api, "_completion", lambda *args: complete)
    made = client.post(url + "/comment-report")
    assert made.status_code == 200, made.text
    report = made.json()["comment_report"]
    assert report["findings"][0]["kind"] == "question"
    assert report["findings"][0]["source_ids"] == ["C1"]
    assert report["findings"][0]["transcript_ids"] == [2]
    assert report["transcript_sources"][0]["text"] == "随后讲到缓存。"
    assert report["transcript_sources"][0]["start"] == 1.24
    assert client.post(url + "/comment-report", json={"refresh": True},
                       headers={"X-Client-Id": "bob"}).status_code == 404
    monkeypatch.setattr(study_api, "_completion", lambda *args: lambda prompt: '{"findings":[]}')
    refresh = client.post(url + "/comment-report", json={"refresh": True})
    assert refresh.status_code == 422
    assert client.get(url).json()["comment_report"] == report


def test_obsidian_exports_saved_subtitle_pairs_comment_quotes_and_chapter_evidence(study_env):
    client, store, _ = study_env
    task_id = seed_task(store, comments=[CommentItem(comment_id="1", content="这条原评应该随笔记备份。")])
    url = f"/tasks/{task_id}/study"
    client.post(url + "/chapters")
    client.post(url + "/translation", json={"language": "en"})
    client.post(url + "/comment-report")
    archive_response = client.get(url + "/obsidian")
    with zipfile.ZipFile(io.BytesIO(archive_response.content)) as archive:
        note = archive.read("note.md").decode()
        assert "## 章节" in note and "## 原文" in note
        assert "## 评论观点" in note and "这条原评应该随笔记备份。" in note
        subtitle = archive.read("subtitles/en.md").decode()
        assert "课程用了文件指纹。" in subtitle and "示例译文（en）" in subtitle
        assert "subtitles/en.md" in note
    assert client.get(url + "/obsidian", headers={"X-Client-Id": "bob"}).status_code == 404


@pytest.mark.parametrize('operation', ['save', 'remove'])
def test_stale_study_request_cannot_overwrite_a_new_source_version(study_env, operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.study import study_document

    _, store, _ = study_env
    task_id = seed_task(store)
    old_task = store.get(task_id)
    old_version = study_document(old_task.result).version
    ready, resume = Event(), Event()
    other_store = SQLiteTaskStore(store.db_path)

    def late_write():
        ready.set()
        assert resume.wait(5)
        changes = ({'save': {'frame:1': b'old-image', 'frame-note:1': b'old-note'}}
                   if operation == 'save' else {'remove': ('frame:1', 'frame-note:1')})
        return other_store.update_study(old_task, old_version, **changes)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(late_write)
        try:
            assert ready.wait(5)
            result = store.get(task_id).result
            result.segments[0].text = '修订后的原文。'
            result.transcript = '修订后的原文。\n随后讲到缓存。'
            store.set_succeeded(task_id, result)
            current = store.get(task_id)
            new_version = study_document(current.result).version
            assert new_version != old_version
            assert store.update_study(current, new_version,
                                      save={'frame:1': b'new-image', 'frame-note:1': b'new-note'})
        finally:
            resume.set()
        accepted = pending.result(timeout=5)

    assert store.read_study(task_id, new_version, 'frame:1') == b'new-image'
    assert store.read_study(task_id, new_version, 'frame-note:1') == b'new-note'
    assert store.read_study(task_id, old_version, 'frame:1') is None
    assert accepted is False


def test_study_artifacts_roll_back_together_on_database_error(study_env):
    import sqlite3
    from app.study import study_document

    _, store, _ = study_env
    task = store.get(seed_task(store))
    version = study_document(task.result).version
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER reject_frame_note BEFORE INSERT ON task_study
            WHEN NEW.feature = 'frame-note:1' BEGIN SELECT RAISE(ABORT, 'injected write failure'); END""")

    with pytest.raises(sqlite3.IntegrityError, match='injected write failure'):
        store.update_study(task, version, save={'frame:1': b'image', 'frame-note:1': b'note'})

    assert store.read_study(task.task_id, version, 'frame:1') is None
    assert store.read_study(task.task_id, version, 'frame-note:1') is None


def test_review_keyword_ownership_schedule_and_source_version(study_env, monkeypatch):
    client, store, _ = study_env
    task = seed_task(store, texts=("缓存命中后读取缓存。", "缓存命中后读取缓存。", "别的内容。"))
    url = f"/tasks/{task}/study/cards"
    body = {"source": "keyword", "keyword": "缓存"}
    assert client.get(url).json()["cards"] == []
    assert client.post(url, json={"source": "keyword", "keyword": "  "}).status_code == 422
    assert client.post(url, json={"source": "keyword", "keyword": "不存在"}).status_code == 422
    created = client.post(url, json=body).json()
    assert created["added"] == 1 and created["skipped"] == 1
    card, = created["cards"]
    assert card["front"] == "____命中后读取____。" and card["back"] == "缓存"
    assert card["block"]["start"] == 0.24 and card["due"]
    target = f'{url}/{card["id"]}'
    other = {"X-Client-Id": "bob"}
    assert client.get(url, headers=other).status_code == 404
    assert client.post(url, json=body, headers=other).status_code == 404
    assert client.get(url + "/download", headers=other).status_code == 404
    assert client.delete(target, headers=other).status_code == 404
    assert client.post(target, json={"grade": "good"}, headers=other).status_code == 404
    assert client.post(target, json={"grade": "invalid"}).status_code == 422
    from app import study_cards
    now = 1800000000
    monkeypatch.setattr(study_cards, "now_seconds", lambda: now)
    for grade, days in [("good", 1), ("good", 6), ("easy", 15), ("again", 1), ("hard", 1)]:
        result = client.post(target, json={"grade": grade})
        assert result.status_code == 200, result.text
        assert result.json() == {"review": {"id": card["id"], "days": days, "next_review": now + days * 86400}}
        saved, = client.post(url, json=body).json()["cards"]
        assert not saved["due"] and saved["next_review"] == now + days * 86400
        assert client.post(target, json={"grade": grade}).status_code == 409
        now += days * 86400
        assert client.get(url).json()["cards"][0]["due"]
    result = store.get(task).result
    result.segments[0].text = "替换后的原文。"
    store.set_succeeded(task, result)
    assert client.get(url).json()["cards"] == []
    assert client.delete(target).status_code == 404


def test_review_bilingual_export_is_stable_and_escaped(study_env, tmp_path):
    import sqlite3
    from contextlib import closing

    client, store, _ = study_env
    task = seed_task(store, texts=("<img src=x>第一句[sound:x.mp3]", "下一行"), plain=True)
    url = f"/tasks/{task}/study/cards"
    body = {"source": "translation", "language": "en"}
    assert client.get(url + "/download").status_code == 409
    assert client.post(url, json=body).status_code == 422
    client.post(f"/tasks/{task}/study/translation", json={"language": "en"}).raise_for_status()
    assert client.post(url, json={**body, "language": "zh"}).status_code == 422
    cards = client.post(url, json=body).json()["cards"]
    assert len(cards) == 2 and cards[0]["block"]["start"] is None
    assert cards[0]["back"].startswith("示例译文（en）")
    guids = []
    for _ in range(2):
        response = client.get(url + "/download")
        assert response.headers["cache-control"] == "private, no-store"
        assert ".apkg" in response.headers["content-disposition"]
        path = tmp_path / "export.db"
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            path.write_bytes(archive.read("collection.anki2"))
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT count(*) FROM cards").fetchone() == (2,)
            notes = db.execute("SELECT guid, flds FROM notes ORDER BY guid").fetchall()
            guids.append({g for g, _ in notes})
            fields = "".join(f for _, f in notes)
            assert "&lt;img" in fields and "<img" not in fields and "[sound:" not in fields
            assert "00:00" not in fields
    assert len(guids[0]) == 2 and guids[0] == guids[1]
    assert len(client.delete(url + "/" + cards[0]["id"]).json()["cards"]) == 1
    assert client.get(url).json()["cards"][0]["id"] == cards[1]["id"]
    client.delete(f"/tasks/{task}").raise_for_status()
    assert client.get(url).status_code == 404


def test_review_ai_requires_exact_evidence_and_ignores_bad_rows(study_env, monkeypatch):
    from app import study_api
    client, store, _ = study_env
    url = f"/tasks/{seed_task(store)}/study/cards"
    rows = [{"id": 1, "front": "用了什么？", "back": "不在原文"},
            {"id": 42, "front": "回答", "back": "缓存"},
            {"id": True, "front": "错误", "back": "文件指纹"}]
    monkeypatch.setattr(study_api, "_completion", lambda *_: lambda prompt: json.dumps({"cards": rows}))
    assert client.post(url, json={"source": "ai"}).status_code == 422
    rows.append({"id": 2, "front": "随后讲到什么？", "back": "缓存"})
    card, = client.post(url, json={"source": "ai"}).json()["cards"]
    assert card["back"] == "缓存" and card["block"]["paragraph"] == 1
    assert card["block"]["text"] == "随后讲到缓存。"


def test_review_sqlite_fallback_and_conflict(study_env, tmp_path):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from app.study import study_document
    from app.study_cards import _database_bytes

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE example (col TEXT)")
        data = _database_bytes(SimpleNamespace(backup=db.backup))
    path = tmp_path / "backup.db"
    path.write_bytes(data)
    with closing(sqlite3.connect(path)) as backup:
        assert backup.execute("SELECT * FROM example").fetchall() == []

    client, store, _ = study_env
    task = store.get(seed_task(store))
    version = study_document(task.result).version
    url = f"/tasks/{task.task_id}/study/cards"
    card, = client.post(url, json={"source": "keyword", "keyword": "缓存"}).json()["cards"]
    old = store.read_study(task.task_id, version, "cards")
    client.post(url + "/" + card["id"], json={"grade": "easy"}).raise_for_status()
    assert not store.update_study(task, version, save={"cards": b"[]"}, expected=("cards", old))
    assert not client.get(url).json()["cards"][0]["due"]



def test_chapters_refresh_preserves_old_chapters_on_failure_and_cleans_titles(study_env, monkeypatch):
    from app import study_api

    client, store, _ = study_env
    task_id = seed_task(store, texts=("刚洗完澡怎么样啊，今天聊聊缓存。", "缓存失效要看 TTL 和主动清理。", "最后总结三种实践。"))
    url = f"/tasks/{task_id}/study"
    calls = 0

    def first_model(prompt):
        nonlocal calls
        calls += 1
        return json.dumps({"chapters": [
            {"id": 2, "title": "**呃，缓存失效机制**", "summary": "讲解 TTL 与主动清理。"},
            {"id": 3, "title": "实践总结", "summary": "归纳三种落地方法。"},
        ]})

    monkeypatch.setattr(study_api, "_completion", lambda *args: first_model)
    created = client.post(url + "/chapters").json()
    assert calls == 1
    assert created["chapters"][0]["title"] == "缓存失效机制"
    assert created["chapter_guide"][0]["title"] == "开场导览"
    assert "刚洗完澡" not in created["chapter_guide"][0]["title"]

    cached = client.post(url + "/chapters", json={"refresh": False}).json()
    assert calls == 1 and cached["chapters"] == created["chapters"]

    monkeypatch.setattr(study_api, "_completion", lambda *args: lambda prompt: '{"chapters":[]}')
    assert client.post(url + "/chapters", json={"refresh": True}).status_code == 422
    assert client.get(url).json()["chapters"] == created["chapters"]

    monkeypatch.setattr(study_api, "_completion", lambda *args: lambda prompt: json.dumps({"chapters": [
        {"id": 1, "title": "开场与问题", "summary": "引出缓存失效主题。"},
        {"id": 3, "title": "三种落地实践", "summary": "给出实际选型建议。"},
    ]}))
    refreshed = client.post(url + "/chapters", json={"refresh": True}).json()
    assert refreshed["chapters"][0]["title"] == "开场与问题"


def test_auto_frames_enforces_ownership_download_gate_and_preserves_manual_notes(study_env, monkeypatch):
    client, store, cfg = study_env
    url_src = "https://www.bilibili.com/video/BV1fZPQzuERu?p=2"
    task_rec = store.create(AnalyzeRequest(url=url_src, use_mock=False, client_id="alice"))
    task_id = task_rec.task_id
    store.set_succeeded(task_id, AnalysisResult(
        mode="summary",
        transcript="第一段内容\n第二段内容\n第三段内容",
        segments=[
            TranscriptSegment(start=0.0, end=2.0, text="第一段内容"),
            TranscriptSegment(start=2.0, end=4.0, text="第二段内容"),
            TranscriptSegment(start=4.0, end=6.0, text="第三段内容"),
        ],
        output="## 要点\n- 内容",
        media=MediaInfo(title="演示", source_url=url_src, duration=6.0),
        diagnostics={"asr_timestamps": True},
    ))
    url = f"/tasks/{task_id}/study"

    # Without cached video and mock=False, allow_download=False must NOT trigger downloads.
    fetched = []
    monkeypatch.setattr(main, "_ensure_source_video", lambda task, path: fetched.append(task.task_id))
    assert client.get(url).json()["video_ready"] is False
    assert client.post(url + "/frames/auto", json={"allow_download": False}).status_code == 409
    assert fetched == []
    assert client.post(url + "/frames/auto", json={"allow_download": True}, headers={"X-Client-Id": "bob"}).status_code == 404
    assert fetched == []

    # Cache a real local video and verify auto extraction + manual note preservation + idempotency.
    video = cfg.media_dir / task_id / "sample.mp4"
    video.parent.mkdir(parents=True)
    subprocess.run([resolve_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=160x90:d=6",
                    "-c:v", "mpeg4", "-y", str(video)], capture_output=True, check=True, timeout=12)
    result = store.get(task_id).result
    result.media.audio_path = str(video)
    store.set_succeeded(task_id, result)

    assert client.get(url).json()["video_ready"] is True
    manual = client.post(url + "/frames", json={"seconds": 2.0, "note": "人工重点笔记"})
    assert manual.status_code == 200
    auto = client.post(url + "/frames/auto", json={"allow_download": False})
    assert auto.status_code == 200, auto.text
    payload = auto.json()
    assert payload["video_ready"] is True
    assert len(payload["frames"]) >= 2
    manual_frame = next(row for row in payload["frames"] if round(row["start"] * 1000) == 2000)
    assert manual_frame["note"] == "人工重点笔记"

    second = client.post(url + "/frames/auto", json={"allow_download": False}).json()
    assert second["added"] == 0
    assert len(second["frames"]) == len(payload["frames"])



def test_clean_chapter_title_preserves_dunder_and_insert_frames_enforces_limit(study_env):
    from app.study import _clean_chapter_title, study_document

    assert _clean_chapter_title("__init__") == "__init__"
    assert _clean_chapter_title("__核心原理__") == "核心原理"
    assert _clean_chapter_title("**Redis 缓存**") == "Redis 缓存"

    _, store, _ = study_env
    task_id = seed_task(store)
    task = store.get(task_id)
    version = study_document(task.result).version
    other_store = SQLiteTaskStore(store.db_path)

    # Pre-populate 23 frames via store 1, including a manual note at t-2000.
    seed_save = {f"frame:t-{i * 2000}": b"\xff\xd8img" for i in range(1, 24)}
    seed_save["frame-note:t-2000"] = "人工笔记".encode()
    assert store.update_study(task, version, save=seed_save)

    # Store 2 tries to insert 3 frames (including colliding t-2000 with auto note); limit=24 allows only 1 new frame.
    ok, added, skipped = other_store.insert_study_frames(
        task,
        version,
        [
            (2000, b"\xff\xd8auto", "自动笔记".encode()),
            (50000, b"\xff\xd8new1", "章节 A".encode()),
            (60000, b"\xff\xd8new2", "章节 B".encode()),
        ],
        limit=24,
    )
    assert ok is True and added == 1 and skipped == 2
    assert len(store.list_study_features(task_id, version, "frame:")) == 24
    assert store.read_study(task_id, version, "frame-note:t-2000") == "人工笔记".encode()
    assert store.read_study(task_id, version, "frame-note:t-50000") == "章节 A".encode()
