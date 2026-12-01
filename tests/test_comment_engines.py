"""Job engine selection and lifecycle regressions; no platform requests."""
import asyncio
import importlib
import sqlite3
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from crawler_service.store import Store


URL = "https://www.bilibili.com/video/BV1nnsS6uEf2/"


def test_old_schema_migration_keeps_data_and_legacy_checkpoint(tmp_path):
    path = tmp_path / "comments.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,owner TEXT,url TEXT,platform TEXT,status TEXT,message TEXT DEFAULT '',created REAL,updated REAL,pages INTEGER DEFAULT 0)")
        db.execute("INSERT INTO jobs VALUES('old','alice',?,'bili','interrupted','',1,1,4)", (URL,))
    store = Store(path)
    store.save("old", [{"comment_id": "9007199254740993", "content": "fixture"}])
    store.save_checkpoint("old", "roots", 42, False)
    migrated = Store(path)
    assert migrated.job("old")["engine"] == "mediacrawler"
    assert migrated.job("old")["total"] == 1
    assert migrated.checkpoint("old", "roots")["cursor"] == 42
    assert migrated.checkpoint("old", "bili_api:v1:roots:time")["cursor"] is None


def test_engine_is_persistent_and_active_job_reuse_ignores_switch(tmp_path):
    store = Store(tmp_path / "comments.db")
    job = store.create("alice", URL, engine="bilibili_api")
    assert store.create("alice", URL, engine="mediacrawler")["id"] == job["id"]
    assert Store(store.path).job(job["id"])["engine"] == "bilibili_api"
    store.status(job["id"], "partial")
    assert store.create("alice", URL, engine="mediacrawler")["engine"] == "mediacrawler"
    assert store.create("bob", URL, engine="bilibili_api")["id"] != job["id"]


@pytest.mark.parametrize("url", ["https://www.douyin.com/video/1", "https://www.kuaishou.com/short-video/a", "https://www.xiaohongshu.com/explore/a"])
def test_other_platforms_keep_legacy_engine(tmp_path, url):
    store = Store(tmp_path / "comments.db")
    assert store.create("alice", url)["engine"] == "mediacrawler"
    with pytest.raises(ValueError):
        store.create("alice", url, engine="bilibili_api")


def test_api_switch_changes_only_new_jobs_and_retry_preserves_engine(monkeypatch, tmp_path):
    api = importlib.import_module("crawler_service.api")
    store = Store(tmp_path / "comments.db")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "STATE", tmp_path)
    monkeypatch.setattr(api, "schedule", lambda _: None)
    monkeypatch.setenv("COMMENT_CRAWLER_TOKEN", "fixture-token")
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "bilibili_api")
    client = TestClient(api.app, headers={"Authorization": "Bearer fixture-token"})
    job = client.post("/jobs", json={"owner": "alice", "url": URL}).json()
    assert job["engine"] == "bilibili_api"
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "mediacrawler")
    assert client.post("/jobs", json={"owner": "alice", "url": URL}).json()["id"] == job["id"]
    store.status(job["id"], "partial")
    retried = client.post(f"/jobs/{job['id']}/retry", params={"owner": "alice"}).json()
    assert retried["engine"] == "bilibili_api"
    assert store.checkpoint(job["id"], "bili_api:v1:roots:time")["cursor"] is None
    new = client.post("/jobs", json={"owner": "bob", "url": URL}).json()
    assert new["engine"] == "mediacrawler"
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "typo")
    assert client.post("/jobs", json={"owner": "carol", "url": URL}).status_code == 400


def test_conditional_worker_status_and_checkpoint_cannot_overwrite_cancel(tmp_path):
    store = Store(tmp_path / "comments.db")
    job = store.create("alice", URL)
    store.status(job["id"], "cancelled")
    assert not store.status(job["id"], "completed", expected=("running", "queued"))
    assert not store.save_checkpoint(job["id"], "bili_api:v1:roots:time", "next", False, expected=("running", "queued"))
    assert store.job(job["id"])["status"] == "cancelled"
    assert store.job(job["id"])["pages"] == 0
    assert store.checkpoint(job["id"], "bili_api:v1:roots:time")["cursor"] is None


def test_duplicate_root_never_reclassifies_a_saved_reply(tmp_path):
    store = Store(tmp_path / "comments.db")
    job = store.create("alice", URL)
    store.save(job["id"], [{"comment_id": "2", "root_comment_id": "1", "parent_comment_id": "1"}])
    store.save(job["id"], [{"comment_id": "2"}])
    row = store.comments(job["id"])[0]
    assert row["root_comment_id"] == "1" and row["parent_comment_id"] == "1"


def test_execute_exit_race_preserves_cancellation(monkeypatch, tmp_path):
    api = importlib.import_module("crawler_service.api")
    store = Store(tmp_path / "comments.db")
    job = store.create("alice", URL)
    monkeypatch.setattr(api, "store", store)
    original = store.status

    def racing_status(job_id, status, message="", **kwargs):
        if status in {"partial", "failed"}:
            original(job_id, "cancelled")
        return original(job_id, status, message, **kwargs)

    class Process:
        def wait(self):
            return 1

    monkeypatch.setattr(api.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(store, "status", racing_status)
    api.execute(job["id"])
    assert store.job(job["id"])["status"] == "cancelled"


def test_worker_rejects_unknown_persisted_engine_without_legacy_fallback(monkeypatch, tmp_path):
    from crawler_service import worker
    monkeypatch.setenv("COMMENT_CRAWLER_STATE", str(tmp_path))
    store = Store(tmp_path / "comments.db")
    job = store.create("alice", URL)
    with store.connect() as db:
        db.execute("UPDATE jobs SET engine='unknown' WHERE id=?", (job["id"],))
    monkeypatch.setattr(worker, "runtime_status", lambda: pytest.fail("Unknown engine must not fall back"))
    asyncio.run(worker.run(job["id"]))
    assert store.job(job["id"])["status"] == "blocked"


def test_browser_import_is_marked_before_rows_or_report_exist(monkeypatch, tmp_path):
    from crawler_service import worker
    monkeypatch.setenv("COMMENT_CRAWLER_STATE", str(tmp_path))
    store = Store(tmp_path / "comments.db")
    imported = store.create("alice", URL, reuse_active=False, source="local-browser")
    assert imported["source"] == "local-browser"
    crawl = store.create("alice", URL, engine="bilibili_api")
    assert crawl["id"] != imported["id"]
    monkeypatch.setattr(worker, "runtime_status", lambda: pytest.fail("Import must never run"))
    asyncio.run(worker.run(imported["id"]))
    assert store.job(imported["id"])["status"] == "queued"
