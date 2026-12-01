"""Regressions from independent review, using synthetic platform responses."""
import asyncio
import importlib
from unittest.mock import AsyncMock

import httpx
import pytest

from crawler_service import bilibili_client as boundary
from tests.test_bilibili_collector import setup, reply, page, collect
from tests.test_bilibili_api_crawler import subpage


@pytest.mark.parametrize("case", ["root_to_reply", "cross_root", "self_parent"])
def test_conflicting_identity_is_rejected_without_moving_saved_rows(setup, case):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=1), reply(2, count=1 if case == "cross_root" else 0)])
    if case == "root_to_reply":
        client.replies.return_value = subpage([reply(2, parent=1)], count=1)
    elif case == "cross_root":
        client.replies.side_effect = [subpage([reply(10, parent=1)], count=1), subpage([reply(10, parent=2)], count=1)]
    else:
        client.replies.return_value = subpage([reply(10, parent=10)], count=1)
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    rows = {r["comment_id"]: r for r in store.comments(job["id"])}
    assert rows["2"]["root_comment_id"] is None
    if case == "cross_root":
        assert rows["10"]["root_comment_id"] == "1"


def test_pending_thread_survives_changed_root_page_on_restart(setup):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=1)])
    client.replies.side_effect = RuntimeError("fixture")
    collect(setup)
    store.status(job["id"], "running")
    client.roots.return_value = page([])
    collect(setup)
    result = store.job(job["id"])
    assert result["status"] == "partial"
    assert "bili_api:v1:reply:1" in result["crawl_report"]["unfinished_streams"]
    client.replies.side_effect = None
    client.replies.return_value = subpage([reply(10, parent=1)], count=1)
    store.status(job["id"], "running")
    collect(setup)
    assert store.job(job["id"])["status"] == "completed"


def test_short_reply_page_cannot_be_filled_by_preview(setup):
    store, job, client = setup
    root = reply(1, count=3)
    root["replies"] = [reply(12, parent=1)]
    client.roots.return_value = page([root])
    client.replies.side_effect = [subpage([reply(10, parent=1)], count=3), subpage([reply(11, parent=1)], num=2, count=3)]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"


@pytest.mark.parametrize("stage", ["auth", "wbi"])
@pytest.mark.parametrize("code", [-352, -403, -101])
def test_real_library_business_rejection_is_checked_before_data(stage, code, monkeypatch):
    lib = pytest.importorskip("bilibili_api")
    requests = []
    def respond(request):
        requests.append(request.url.path)
        assert request.url.path == "/x/web-interface/nav"
        return httpx.Response(200, json={"code": code, "message": "fixture rejection", "data": {
            "isLogin": False, "wbi_img": {"img_url": "https://i0.hdslb.com/" + "a"*32 + ".png", "sub_url": "https://i0.hdslb.com/" + "b"*32 + ".png"}}})
    monkeypatch.setattr(boundary.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    async def run():
        client = boundary.BilibiliClient("SESSDATA=fixture", interval=0)
        lib.recalculate_wbi()
        try:
            with pytest.raises(boundary.BilibiliError) as error:
                if stage == "auth":
                    await client.validate()
                else:
                    from bilibili_api.utils.network import _get_nav
                    await _get_nav()
            assert error.value.kind == ("login" if code == -101 else "restricted")
        finally:
            await client.aclose()
    asyncio.run(run())
    assert len(requests) == 1


def test_cancel_then_immediate_retry_is_scheduled_after_process_exit(setup, monkeypatch):
    store, job, _ = setup
    api = importlib.import_module("crawler_service.api")
    monkeypatch.setattr(api, "store", store)
    store.status(job["id"], "queued")
    api.scheduled.add(job["id"])
    calls = []
    class Process:
        def wait(self):
            store.status(job["id"], "cancelled")
            api.retry(job["id"], job["owner"])
            return 1
    monkeypatch.setattr(api.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(api, "schedule", calls.append)
    api.execute(job["id"])
    assert store.job(job["id"])["status"] == "queued"
    assert calls == [job["id"]]


def test_retry_of_display_gap_restarts_time_scan(setup, monkeypatch):
    store, job, client = setup
    client.info.return_value = {"aid": 123, "stat": {"reply": 2}}
    client.roots.return_value = page([reply(1)])
    collect(setup)
    api = importlib.import_module("crawler_service.api")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "schedule", lambda _: None)
    api.retry(job["id"], job["owner"])
    client.roots.return_value = page([reply(1), reply(2)])
    collect(setup)
    assert client.roots.await_count == 2
    assert store.job(job["id"])["status"] == "completed"


def test_cancelled_queued_future_can_be_reactivated_without_duplicate_schedule(setup, monkeypatch):
    store, job, _ = setup
    api = importlib.import_module("crawler_service.api")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "schedule", lambda _: pytest.fail("Existing future must be reused"))
    api.scheduled.add(job["id"])
    store.status(job["id"], "cancelled")
    try:
        assert api.retry(job["id"], job["owner"])["status"] == "queued"
    finally:
        api.scheduled.discard(job["id"])


def test_reply_page_size_change_and_overlap_remain_partial(setup):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=4)])
    client.replies.side_effect = [subpage([reply(10, parent=1), reply(11, parent=1)], count=4),
                                  subpage([reply(12, parent=1)], num=2, size=3, count=4)]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"


def test_discovery_manifest_is_atomic_with_root_data(setup, monkeypatch):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=1)])
    class PowerLoss(BaseException):
        pass
    def crash(*args):
        raise PowerLoss()
    collector = importlib.import_module("crawler_service.bilibili_collector")
    monkeypatch.setattr(collector.BilibiliCollector, "replies", crash)
    with pytest.raises(PowerLoss):
        collect(setup)
    assert store.bilibili_threads(job["id"]) == [{"id": "1", "expected": 1}]
    assert not store.checkpoint(job["id"], "bili_api:v1:reply:1")["done"]
