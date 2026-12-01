"""Upgrade legacy API checkpoints without inventing reply counts or losing data."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from crawler_service.bilibili_collector import BilibiliCollector, REPLY_PREFIX, ROOT_STREAM
from crawler_service.store import Store


URL = "https://www.bilibili.com/video/av123"


def historical_job(tmp_path, *, expected=1):
    store = Store(tmp_path / "comments.db")
    job = store.create("account:" + "a" * 32, URL, engine="bilibili_api")
    # Before the discovery manifest existed, roots were saved without rcount.
    store.save(job["id"], [{"comment_id": "1", "content": "fixture"}])
    if expected == 1 and type(expected) is int:
        store.save(job["id"], [{"comment_id": "10", "root_comment_id": "1", "parent_comment_id": "1"}])
    store.save_checkpoint(job["id"], REPLY_PREFIX + "1",
                          {"next_page": 2, "expected": expected, "seen": []}, True)
    store.save_checkpoint(job["id"], ROOT_STREAM,
                          {"offset": "second", "offsets": [], "pages": []}, False)
    store.status(job["id"], "interrupted")
    return store, job


def root(cid, expected=0):
    return {"rpid": cid, "parent": 0, "rcount": expected,
            "content": {"message": "fixture"}, "member": {"uname": "fixture"}}


def client_with(roots):
    client = type("Client", (), {})()
    client.validate = AsyncMock(return_value=True)
    client.info = AsyncMock(return_value={"aid": 123, "stat": {"reply": 3}})
    client.roots = AsyncMock(return_value={"replies": roots, "cursor": {"is_end": True}})
    child = root(10)
    child["parent"] = 1
    client.replies = AsyncMock(return_value={"replies": [child], "page": {"num": 1, "size": 20, "count": 1}})
    return client


def test_historical_expected_is_backfilled_idempotently_without_changing_checkpoints(tmp_path):
    store, job = historical_job(tmp_path)
    before = store.checkpoint(job["id"], REPLY_PREFIX + "1")
    for _ in range(2):
        store = Store(store.path)
        assert store.bilibili_threads(job["id"]) == [{"id": "1", "expected": 1}]
        assert store.checkpoint(job["id"], REPLY_PREFIX + "1") == before
        assert store.checkpoint(job["id"], ROOT_STREAM)["cursor"]["offset"] == "second"
    # A newer observed rcount must win over the historical checkpoint on restart.
    store.save(job["id"], [{"comment_id": "1"}], discovered_replies={"1": 2})
    assert Store(store.path).bilibili_threads(job["id"]) == [{"id": "1", "expected": 2}]


@pytest.mark.parametrize("expected", [None, True, -1, 1.5, "2", {"count": 2}])
def test_untrusted_historical_expected_stays_unknown(tmp_path, expected):
    store, job = historical_job(tmp_path, expected=expected)
    assert Store(store.path).bilibili_threads(job["id"]) == [{"id": "1", "expected": None}]


def test_historical_reply_manifest_allows_resuming_past_saved_roots(tmp_path):
    store, job = historical_job(tmp_path)
    store = Store(store.path)
    assert store.requeue(job["id"])
    client = client_with([root(2)])
    result = asyncio.run(BilibiliCollector(store, job, client, interval=0).run())
    assert result["status"] == "completed"
    assert result["total"] == 3
    assert result["crawl_report"]["accessible_scope_verified"] is True
    assert client.roots.await_args.args == (123, "time", "second")


def test_unknown_historical_count_retries_from_start_and_can_complete(tmp_path):
    store, job = historical_job(tmp_path, expected=None)
    store = Store(store.path)
    assert store.requeue(job["id"])
    assert store.checkpoint(job["id"], ROOT_STREAM)["cursor"] is None
    assert store.job(job["id"])["total"] == 1
    client = client_with([root(1, 1), root(2)])
    result = asyncio.run(BilibiliCollector(store, job, client, interval=0).run())
    assert result["status"] == "completed"
    assert result["total"] == 3
    assert store.bilibili_threads(job["id"]) == [{"id": "1", "expected": 1}, {"id": "2", "expected": 0}]
    assert client.roots.await_args.args == (123, "time", "")


def test_rescan_keeps_unreturned_unknown_thread_unverified_and_retryable(tmp_path):
    store, job = historical_job(tmp_path, expected=None)
    store = Store(store.path)
    assert store.requeue(job["id"])
    client = client_with([root(2)])
    result = asyncio.run(BilibiliCollector(store, job, client, interval=0).run())
    assert result["status"] == "partial"
    assert result["total"] == 2
    assert result["crawl_report"]["accessible_scope_verified"] is False
    assert REPLY_PREFIX + "1" in result["crawl_report"]["unfinished_streams"]
    assert store.requeue(job["id"])
    assert store.checkpoint(job["id"], ROOT_STREAM)["cursor"] is None
    assert store.job(job["id"])["total"] == 2
