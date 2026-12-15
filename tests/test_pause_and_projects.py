from __future__ import annotations

from dataclasses import replace
import threading

from fastapi.testclient import TestClient

from app import main
from app.project_store import ProjectStore, build_project_context
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo, TaskStatus, TranscriptSegment
from app.task_control import TaskInterrupted, execution_registry
from app.task_queue import TaskQueue
from app.task_store import SQLiteTaskStore


def _make_env(monkeypatch, tmp_path):
    cfg = replace(
        main.settings,
        db_path=tmp_path / "tasks.db",
        tmp_dir=tmp_path / "tmp",
        results_dir=tmp_path / "results",
        media_dir=tmp_path / "media",
        mock_mode=True,
    )
    cfg.ensure_dirs()
    store = SQLiteTaskStore(cfg.db_path)
    queue = TaskQueue(2, queue_capacity=8)
    monkeypatch.setattr(main, "settings", cfg)
    monkeypatch.setattr(main, "task_store", store)
    monkeypatch.setattr(main, "task_queue", queue)
    return cfg, store, queue


def test_pause_resume_and_delete_running_task_with_generation_guard(monkeypatch, tmp_path):
    cfg, store, queue = _make_env(monkeypatch, tmp_path)
    started = threading.Event()
    release = threading.Event()
    runs: list[int] = []

    def fake_analyze(request, task_id, runtime_settings, **kwargs):
        runs.append(1)
        if len(runs) == 1:
            started.set()
            # Wait until paused or released
            for _ in range(80):
                execution_registry.raise_if_stopped(task_id)
                if release.wait(0.05):
                    break
            execution_registry.raise_if_stopped(task_id)
        return AnalysisResult(
            mode=request.mode,
            transcript="恢复后完成的逐字稿",
            segments=[TranscriptSegment(start=0.0, end=2.0, text="恢复后完成的逐字稿")],
            output="## 总结\n- 完成",
            media=MediaInfo(title="演示视频", source_url=request.url),
            diagnostics={"transcript_complete": True, "mock_mode": True},
        )

    monkeypatch.setattr("app.workflow.analyze", fake_analyze)
    headers = {"X-Client-Id": "alice"}
    client = TestClient(main.app, headers=headers)
    try:
        resp = client.post("/analyze", json={"url": "https://www.bilibili.com/video/BV1fZPQzuERu", "mode": "summary", "use_mock": True})
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        assert started.wait(4)

        # Pause the running task
        paused = client.post(f"/tasks/{task_id}/pause")
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert client.post(f"/tasks/{task_id}/pause", headers={"X-Client-Id": "bob"}).status_code == 404

        # Wait briefly for old worker to observe pause and exit without overwriting paused -> succeeded
        import time
        time.sleep(0.25)
        assert store.get(task_id).status == TaskStatus.paused

        # Resume -> increments generation and finishes cleanly
        resumed = client.post(f"/tasks/{task_id}/resume")
        assert resumed.status_code == 202
        for _ in range(40):
            cur = client.get(f"/tasks/{task_id}").json()
            if cur["status"] == "succeeded":
                break
            time.sleep(0.05)
        assert cur["status"] == "succeeded"
        assert "总结" in cur["result"]["output"]

        # Test deleting a RUNNING task cleanly (204, no DB revival, no result JSON resurrection)
        started.clear()
        runs.clear()
        resp2 = client.post("/analyze", json={"url": "https://www.bilibili.com/video/BV1fZPQzuERu?p=2", "mode": "summary", "use_mock": True})
        task2_id = resp2.json()["task_id"]
        assert started.wait(4)
        assert client.delete(f"/tasks/{task2_id}").status_code == 204
        assert client.get(f"/tasks/{task2_id}").status_code == 404
        release.set()
        time.sleep(0.25)
        assert store.get(task2_id) is None
        assert not (cfg.results_dir / f"{task2_id}.json").exists()
    finally:
        release.set()
        queue.shutdown(wait=True)
        client.close()


def test_projects_crud_ownership_fair_context_and_chat_clear_guard(monkeypatch, tmp_path):
    cfg, store, queue = _make_env(monkeypatch, tmp_path)
    alice = TestClient(main.app, headers={"X-Client-Id": "alice"})
    bob = TestClient(main.app, headers={"X-Client-Id": "bob"})
    try:
        # Create project for Alice
        proj = alice.post("/projects", json={"name": "RAG 面试合集", "description": "多视频整理"}).json()
        pid = proj["project_id"]
        assert bob.get(f"/projects/{pid}").status_code == 404
        assert bob.delete(f"/projects/{pid}").status_code == 404

        # Seed two completed tasks for Alice and one for Bob
        t1 = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1a", use_mock=True, client_id="alice"), owner_id="alice")
        store.set_succeeded(t1.task_id, AnalysisResult(
            mode=AnalysisMode.summary, transcript="短视频重点：向量检索与重排。", segments=[], output="## A",
            media=MediaInfo(title="视频A", source_url="https://www.bilibili.com/video/BV1a"),
        ))
        t2 = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1b", use_mock=True, client_id="alice"), owner_id="alice")
        store.set_succeeded(t2.task_id, AnalysisResult(
            mode=AnalysisMode.summary, transcript="长视频内容：" + ("精排策略与缓存设计。" * 50), segments=[], output="## B",
            media=MediaInfo(title="视频B", source_url="https://www.bilibili.com/video/BV1b"),
        ))
        tbob = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1c", use_mock=True, client_id="bob"), owner_id="bob")
        store.set_succeeded(tbob.task_id, AnalysisResult(
            mode=AnalysisMode.summary, transcript="Bob 私密内容", segments=[], output="## C",
            media=MediaInfo(title="视频C", source_url="https://www.bilibili.com/video/BV1c"),
        ))

        # Assign Alice's tasks; reject Bob's task or cross-owner assignment
        assert alice.patch(f"/tasks/{t1.task_id}/project", json={"project_id": pid}).status_code == 200
        assert alice.patch(f"/tasks/{t2.task_id}/project", json={"project_id": pid}).status_code == 200
        assert alice.patch(f"/tasks/{tbob.task_id}/project", json={"project_id": pid}).status_code == 404
        assert bob.patch(f"/tasks/{tbob.task_id}/project", json={"project_id": pid}).status_code == 404

        # Fair water-filling truncation preserves 100% of short video A when capping long video B
        ctx, sources, diag = build_project_context([store.get(t1.task_id), store.get(t2.task_id)], max_chars=360)
        assert len(ctx) <= 360
        assert diag["truncated"] is True
        assert sources[0]["truncated"] is False
        assert sources[1]["truncated"] is True
        assert "向量检索与重排" in ctx

        # 50 videos x 100-char titles still strictly respects max_chars budget
        many = [
            store.get(t2.task_id).model_copy(update={
                "task_id": f"bulk-{i}",
                "result": store.get(t2.task_id).result.model_copy(update={
                    "title": f"视频标题{i:02d}_" + ("测试" * 45),
                    "transcript": "跨视频内容测试。" * 600,
                }),
            })
            for i in range(50)
        ]
        bulk_ctx, _, _ = build_project_context(many, max_chars=180_000)
        assert len(bulk_ctx) <= 180_000

        # Multi-video project chat (reject empty task_ids or foreign task_ids)
        assert alice.post(f"/projects/{pid}/chat", json={"question": "总结", "task_ids": []}).status_code == 422
        assert alice.post(f"/projects/{pid}/chat", json={"question": "总结", "task_ids": [tbob.task_id]}).status_code == 403
        reply = alice.post(f"/projects/{pid}/chat", json={"question": "综合总结这两个视频"})
        assert reply.status_code == 200, reply.text
        data = reply.json()
        assert data["answer"] and data["diagnostics"]["video_count"] == 2
        assert len(alice.get(f"/projects/{pid}").json()["messages"]) == 2

        # Clearing chat bumps chat_generation so stale append_turn is ignored
        ps = ProjectStore(cfg.db_path)
        assert alice.delete(f"/projects/{pid}/messages").status_code == 204
        assert ps.append_turn(pid, "alice", "旧问题", "旧回答", expected_generation=0) is False
        assert alice.get(f"/projects/{pid}").json()["messages"] == []

        # Deleting project keeps Alice's tasks intact (unassigned)
        assert alice.delete(f"/projects/{pid}").status_code == 204
        assert store.get(t1.task_id) is not None and store.get(t1.task_id).project_id is None

        # Anonymous requests without X-Client-Id must be rejected with 401 (never share NULL owner bucket)
        anon = TestClient(main.app)
        try:
            assert anon.get("/projects").status_code == 401
            assert anon.post("/projects", json={"name": "Anon"}).status_code == 401
            assert anon.patch(f"/tasks/{t1.task_id}/project", json={"project_id": None}).status_code == 401
        finally:
            anon.close()
    finally:
        queue.shutdown(wait=True)
        alice.close()
        bob.close()


def test_b1_b2_generation_pinned_exception_and_fast_resume_after_handle_end(tmp_path):
    """Exact regression tests for B1 (stale exception cannot fail resumed gen) and B2 (resume after handle.end)."""
    import time

    store = SQLiteTaskStore(tmp_path / "tasks.db")
    queue = TaskQueue(2, queue_capacity=8)
    try:
        # B1: stale gen-0 unhandled exception must not overwrite resumed gen-1 state.
        t = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1b1", use_mock=True, client_id="alice"), owner_id="alice")
        allow_crash = threading.Event()
        entered = threading.Event()

        def gen0_crash():
            entered.set()
            allow_crash.wait(3)
            raise RuntimeError("boom from stale gen 0")

        gen1_ran = threading.Event()

        def gen1_ok():
            gen1_ran.set()
            assert store.set_running(t.task_id, generation=1)
            store.set_succeeded(
                t.task_id,
                AnalysisResult(
                    mode=AnalysisMode.summary, transcript="ok", segments=[], output="done",
                    media=MediaInfo(title="v", source_url="https://www.bilibili.com/video/BV1b1"),
                ),
                generation=1,
            )

        queue.submit(t.task_id, store, gen0_crash, generation=0)
        assert entered.wait(3)
        queue.pause_task(t.task_id, store)
        resumed = store.resume_paused(t.task_id, "alice")
        assert resumed is not None and resumed.run_generation == 1

        # B2: even if gen-0 handle already ended while gen-0 is still in _active, submit(generation=1) must succeed!
        h = execution_registry.get(t.task_id)
        if h is not None:
            execution_registry.end(h)
        queue.submit(t.task_id, store, gen1_ok, generation=resumed.run_generation)
        allow_crash.set()
        assert gen1_ran.wait(3)
        for _ in range(30):
            cur = store.get(t.task_id)
            if cur and cur.status == TaskStatus.succeeded:
                break
            time.sleep(0.05)
        final = store.get(t.task_id)
        assert final is not None and final.run_generation == 1
        assert final.status == TaskStatus.succeeded
    finally:
        queue.shutdown(wait=True)


def test_b3_deleted_task_ordinary_error_cleans_late_tmp_files(monkeypatch, tmp_path):
    """Exact regression test for B3: ordinary WorkflowError after deletion still cleans late tmp files."""
    from app.errors import WorkflowError
    from app import workflow

    cfg, store, queue = _make_env(monkeypatch, tmp_path)
    monkeypatch.setattr(workflow, "settings", cfg)
    t = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1b3", use_mock=True, client_id="alice"), owner_id="alice")
    late_dir = cfg.tmp_dir / t.task_id / "images"

    def fake_analyze(request, task_id, runtime_settings, **kwargs):
        store.delete(task_id)
        late_dir.mkdir(parents=True, exist_ok=True)
        (late_dir / "img1.jpg").write_bytes(b"late")
        raise WorkflowError("second image download failed")

    monkeypatch.setattr(workflow, "analyze", fake_analyze)
    try:
        workflow.run_analysis_task(t.task_id, t.request, store)
        assert store.get(t.task_id) is None
        assert not (cfg.tmp_dir / t.task_id).exists()
    finally:
        queue.shutdown(wait=True)


def test_b1_delayed_pause_for_gen0_cannot_pause_resumed_gen1(monkeypatch, tmp_path):
    """Exact regression for B1: a slow pause_task(gen=0) returning after resume(gen=1) must not pause gen 1."""
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    queue = TaskQueue(2, queue_capacity=8)
    t = store.create(AnalyzeRequest(url="https://www.bilibili.com/video/BV1p0", use_mock=True, client_id="alice"), owner_id="alice")
    store.set_running(t.task_id, generation=0)

    # Simulate gen-0 worker already paused and user resumed to gen-1 running BEFORE stale pause_task returns.
    assert store.set_paused(t.task_id, "paused by worker", generation=0)
    resumed = store.resume_paused(t.task_id, "alice")
    assert resumed is not None and resumed.run_generation == 1
    assert store.set_running(t.task_id, generation=1)

    # Now stale pause request for gen=0 calls pause_task(..., generation=0) -> must NOT touch gen=1!
    assert queue.pause_task(t.task_id, store, generation=0) is False
    cur = store.get(t.task_id)
    assert cur is not None and cur.run_generation == 1 and cur.status == TaskStatus.running
    queue.shutdown(wait=True)


def test_chat_prompts_do_not_cap_answers_at_300_chars():
    from app.prompts import build_chat_prompt

    single = build_chat_prompt("请详细总结核心方法", "测试逐字稿")
    assert "300 字以内" not in single
    assert "300字" not in single

    proj = build_chat_prompt(
        "综合梳理所有视频",
        "<source_transcript index=\"1\" title=\"A\">内容</source_transcript>",
        metadata={"chat_scope": "project", "video_title": "项目A"},
    )
    assert "300 字以内" not in proj
    assert "不要人为限制字数" in proj
    assert "[视频 N]" in proj
