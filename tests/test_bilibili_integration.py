"""Service API -> persisted engine -> real worker -> collector -> JSONL, offline."""
import asyncio
import importlib
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from crawler_service import bilibili_client, bilibili_collector, worker
from crawler_service.store import Store
from tests.test_bilibili_collector import page, reply


@pytest.mark.parametrize("use_replica", [True, False])
def test_owned_job_full_pipeline_export_and_missing_other_owner_cookies(monkeypatch, tmp_path, caplog, use_replica):
    monkeypatch.setenv("COMMENT_CRAWLER_STATE", str(tmp_path))
    monkeypatch.setenv("COMMENT_CRAWLER_TOKEN", "synthetic-token")
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "bilibili_api")
    api = importlib.import_module("crawler_service.api")
    store = Store(tmp_path / "comments.db")
    monkeypatch.setattr(api, "STATE", tmp_path)
    monkeypatch.setattr(api, "store", store)
    owner_a, owner_b = "account:" + "a" * 32, "account:" + "b" * 32
    clients = []
    class Client:
        def __init__(self, cookies):
            assert cookies == "SESSDATA=synthetic=a; bili_jct=fixture"
            self.validate = AsyncMock(return_value=True)
            self.info = AsyncMock(return_value={"aid": 123, "title": "fixture", "stat": {"reply": 3}})
            root = reply(1, count=2)
            root["replies"] = [reply(10, parent=1)]
            self.roots = AsyncMock(return_value=page([root]))
            self.replies = AsyncMock(return_value={"replies": [reply(10, parent=1), reply(11, parent=10)], "page": {"num": 1, "size": 20, "count": 2}})
            self.aclose = AsyncMock()
            clients.append(self)
    monkeypatch.setattr(bilibili_client, "BilibiliClient", Client)
    collector = bilibili_collector.BilibiliCollector
    monkeypatch.setattr(bilibili_collector, "BilibiliCollector", lambda *args: collector(*args, interval=0))
    monkeypatch.setattr(worker, "runtime_status", lambda: (_ for _ in ()).throw(AssertionError("No MediaCrawler preflight")))
    monkeypatch.setattr(api, "schedule", lambda job_id: asyncio.run(worker.run(job_id)))
    client = TestClient(api.app, headers={"Authorization": "Bearer synthetic-token"})
    if use_replica:
        content = ("# Netscape HTTP Cookie File\n"
                   ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsynthetic=a\n"
                   ".bilibili.com\tTRUE\t/\tTRUE\t0\tbili_jct\tfixture\n"
                   "www.bilibili.com\tFALSE\t/\tTRUE\t0\tSESSDATA\twrong-host\n"
                   "api.bilibili.com\tFALSE\t/private\tTRUE\t0\tSESSDATA\twrong-path\n")
        now = time.time()
        client.put("/platforms/bili/credential", params={"owner": owner_a}, json={
            "content": content, "expires_at": None, "verified_at": now,
            "revision": "example", "updated_at": now, "status": "active",
        }).raise_for_status()
    else:
        client.put("/platforms/bili/cookies", params={"owner": owner_a},
                   json={"content": "SESSDATA=synthetic=a; bili_jct=fixture"}).raise_for_status()
    job = client.post("/jobs", json={"owner": owner_a, "url": "https://www.bilibili.com/video/av123"}).json()
    result = client.get(f"/jobs/{job['id']}", params={"owner": owner_a}).json()
    assert result["engine"] == "bilibili_api" and result["status"] == "completed"
    assert (result["total"], result["roots"], result["replies"]) == (3, 1, 2)
    assert result["crawl_report"]["accessible_scope_verified"] is True
    assert "source" not in result
    rows = client.get(f"/jobs/{job['id']}/export", params={"owner": owner_a}).text.splitlines()
    assert len(rows) == 3 and json.loads(rows[2])["parent_comment_id"] == "10"
    assert client.get(f"/jobs/{job['id']}/export", params={"owner": owner_b}).status_code == 404
    missing = client.post("/jobs", json={"owner": owner_b, "url": "https://www.bilibili.com/video/av123"}).json()
    assert client.get(f"/jobs/{missing['id']}", params={"owner": owner_b}).json()["status"] == "needs_login"
    assert len(clients) == 1 and clients[0].aclose.await_count == 1
    assert "synthetic=a" not in caplog.text and "synthetic-token" not in caplog.text
    assert "中文," not in caplog.text
