"""Synthetic response fixtures only; all network boundaries are replaced."""
import asyncio
import copy
from unittest.mock import AsyncMock

import httpx
import pytest

from crawler_service import bilibili_collector as bili
from crawler_service.store import Store
from tests.test_bilibili_collector import collect, page, reply, setup


ROOTS = "bili_api:v1:roots:time"


def subpage(rows, *, num=1, size=2, count=0):
    return {"replies": rows, "page": {"num": num, "size": size, "count": count}}


def test_large_string_ids_and_preview_overlap_keep_parent_and_pictures(setup):
    store, job, client = setup
    root = reply("9007199254740993123", count=2)
    root["rpid_str"] = root.pop("rpid")
    child = reply("9007199254740993124", parent=root["rpid_str"])
    root["replies"] = [child]
    client.roots.return_value = page([root])
    client.replies.return_value = subpage([child, reply("9007199254740993125", parent=child["rpid"])], count=2)
    collect(setup)
    assert store.job(job["id"])["status"] == "completed"
    assert store.job(job["id"])["total"] == 3
    rows = store.comments(job["id"], scope="replies", root_id=root["rpid_str"])
    assert rows[1]["parent_comment_id"] == "9007199254740993124"
    assert rows[1]["root_comment_id"] == "9007199254740993123"


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("rcount"),
    lambda r: r.update(rcount="invalid"),
    lambda r: r.update(content=[]),
    lambda r: r.update(member="bad"),
    lambda r: r.pop("rpid"),
    lambda r: r.update(rpid=1.5),
    lambda r: r.update(parent=123),
])
def test_malformed_comments_never_complete(setup, mutate):
    store, job, client = setup
    row = reply(1)
    mutate(row)
    client.roots.return_value = page([reply(9), row])
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert store.job(job["id"])["total"] >= 1
    assert not store.checkpoint(job["id"], ROOTS)["done"]


@pytest.mark.parametrize("payload", [
    {"replies": [reply(10, parent=1)]},
    subpage([reply(10, parent=1)], count=2, num=2),
    subpage([], count=2),
    subpage([reply(10, parent=1)], count=3),
    subpage([reply(10, parent=1)], count=2, size=0),
])
def test_unverified_reply_page_never_advances_root(setup, payload):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=2)])
    client.replies.return_value = payload
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert store.checkpoint(job["id"], ROOTS)["cursor"] is None
    assert not store.checkpoint(job["id"], "bili_api:v1:reply:1")["done"]


def test_repeated_page_with_different_offset_stops(setup):
    store, job, client = setup
    client.roots.side_effect = [page([reply(1)], end=False, offset="a"), page([reply(1)], end=False, offset="b")]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert client.roots.await_count == 2


def test_missing_end_flag_saves_returned_rows_but_is_partial(setup):
    store, job, client = setup
    client.roots.return_value = {"replies": [reply(1)]}
    collect(setup)
    assert store.job(job["id"])["total"] == 1
    assert store.job(job["id"])["status"] == "partial"


@pytest.mark.parametrize("status", [403, 412, 429])
def test_platform_rejection_stops_after_one_attempt_without_leaking_details(setup, status, caplog):
    store, job, client = setup
    request = httpx.Request("GET", "https://api.bilibili.com/?SESSDATA=secret")
    response = httpx.Response(status, request=request, headers={"Retry-After": "60"})
    client.roots.side_effect = httpx.HTTPStatusError("private comment and SESSDATA=secret", request=request, response=response)
    collect(setup)
    result = store.job(job["id"])
    assert result["status"] == "blocked"
    assert client.roots.await_count == 1
    assert "secret" not in result["message"] + caplog.text


@pytest.mark.parametrize("code,text", [(-352, "captcha secret"), (-102, "banned"), (-509, "frequent"), (-403, "denied"), (-400, "max offset exceeded secret")])
def test_api_rejection_is_never_retried(setup, code, text):
    store, job, client = setup
    error = RuntimeError(text)
    error.code = code
    client.roots.side_effect = error
    collect(setup)
    assert client.roots.await_count == 1
    assert store.job(job["id"])["status"] == "blocked"


def test_transient_network_retry_is_bounded_and_auth_timeout_is_not_expired(setup):
    store, job, client = setup
    client.validate.side_effect = TimeoutError("secret")
    collector = bili.BilibiliCollector(store, job, client, interval=0, sleep=AsyncMock())
    asyncio.run(collector.run())
    assert client.validate.await_count == 3
    assert not client.info.await_count
    assert store.job(job["id"])["status"] == "failed"
    assert "secret" not in store.job(job["id"])["message"]


def test_temporary_network_failure_can_recover(setup):
    store, job, client = setup
    client.roots.side_effect = [httpx.ConnectError("fixture"), page([reply(1)])]
    asyncio.run(bili.BilibiliCollector(store, job, client, interval=0, sleep=AsyncMock()).run())
    assert client.roots.await_count == 2
    assert store.job(job["id"])["status"] == "completed"


def test_task_total_timeout_preserves_committed_data(setup):
    store, job, client = setup
    async def pending(*args):
        await asyncio.sleep(10)
    calls = 0
    async def roots(*args):
        nonlocal calls
        calls += 1
        return page([reply(1)], end=False, offset="second") if calls == 1 else await pending()
    client.roots.side_effect = roots
    asyncio.run(bili.BilibiliCollector(store, job, client, interval=0, total_timeout=1).run())
    assert store.job(job["id"])["status"] == "partial"
    assert store.job(job["id"])["total"] == 1


def test_reply_count_change_reopens_completed_stream_on_root_replay(setup):
    store, job, client = setup
    first = reply(1, count=1)
    # Second root fails, so the root page is replayed on retry.
    client.roots.return_value = page([first, reply(2, count=1)])
    client.replies.side_effect = [subpage([reply(10, parent=1)], count=1), RuntimeError("fixture")]
    collect(setup)
    assert store.checkpoint(job["id"], "bili_api:v1:reply:1")["done"]
    client.roots.return_value = page([reply(1, count=2), reply(2, count=1)])
    client.replies.side_effect = [subpage([reply(10, parent=1), reply(11, parent=1)], count=2), subpage([reply(20, parent=2)], count=1)]
    store.status(job["id"], "running")
    collect(setup)
    assert store.job(job["id"])["status"] == "completed"
    assert store.job(job["id"])["replies"] == 3


def test_power_loss_after_write_replays_same_page_without_duplicates(setup, monkeypatch):
    store, job, client = setup
    client.roots.return_value = page([reply(1), reply(2)])
    original = store.save_checkpoint
    class PowerLoss(BaseException):
        pass
    def crash(job_id, stream, *args, **kwargs):
        if stream == ROOTS:
            raise PowerLoss()
        return original(job_id, stream, *args, **kwargs)
    monkeypatch.setattr(store, "save_checkpoint", crash)
    with pytest.raises(PowerLoss):
        collect(setup)
    assert store.job(job["id"])["total"] == 2
    assert store.checkpoint(job["id"], ROOTS)["cursor"] is None
    monkeypatch.setattr(store, "save_checkpoint", original)
    store.recover()
    assert store.job(job["id"])["status"] == "interrupted"
    store.status(job["id"], "running")
    collect(setup)
    assert store.job(job["id"])["total"] == 2
    assert store.job(job["id"])["status"] == "completed"
    assert [c.args[2] for c in client.roots.await_args_list] == ["", ""]


def test_completed_reply_stream_is_reverified_on_retry(setup):
    """已完成回复流在断点重跑时也要从头复核：同 rcount 的删+增替换不能漏。"""
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=1), reply(2, count=1)])
    client.replies.side_effect = [subpage([reply(10, parent=1)], count=1), RuntimeError("fixture")]
    collect(setup)
    client.replies.reset_mock()
    client.replies.side_effect = [subpage([reply(10, parent=1)], count=1),
                                  subpage([reply(20, parent=2)], count=1)]
    store.status(job["id"], "running")
    collect(setup)
    assert [c.args[1] for c in client.replies.await_args_list] == ["1", "2"]
    assert store.job(job["id"])["status"] == "completed"


def test_displayed_count_gap_is_unverified_even_when_streams_end(setup):
    store, job, client = setup
    client.info.return_value = {"aid": 123, "title": "fixture", "stat": {"reply": 9}}
    client.roots.return_value = page([reply(1)])
    collect(setup)
    result = store.job(job["id"])
    assert result["status"] == "partial"
    assert result["crawl_report"]["displayed_gap"] == 8
    assert result["crawl_report"]["roots_end"] is True
    assert "原因未确认" in result["message"]


def test_zero_reply_stream_never_calls_reply_endpoint(setup):
    store, job, client = setup
    client.roots.return_value = page([reply(1)])
    collect(setup)
    assert client.replies.await_count == 0
    assert store.checkpoint(job["id"], "bili_api:v1:reply:1")["done"]
    assert store.job(job["id"])["status"] == "completed"


def test_invalid_picture_urls_are_discarded(setup):
    store, job, client = setup
    root = reply(1)
    root["content"]["pictures"] += [{"img_src": "javascript:alert(1)"}, {"img_src": "http://127.0.0.1/private"}, {"img_src": "https://evil.example/x"}]
    client.roots.return_value = page([root])
    collect(setup)
    assert store.comments(job["id"])[0]["pictures"] == ["https://i0.hdslb.com/a.jpg"]


def test_pinned_duplicate_preserves_preview_from_both_copies(setup):
    store, job, client = setup
    root = reply(1, count=2)
    root["replies"] = [reply(10, parent=1)]
    pinned = reply(1, count=2)
    pinned["replies"] = [reply(11, parent=1)]
    client.roots.return_value = page([root], pinned=[pinned])
    client.replies.side_effect = RuntimeError("fixture")
    collect(setup)
    assert {r["comment_id"] for r in store.comments(job["id"])} == {"1", "10", "11"}
    assert store.job(job["id"])["status"] == "partial"


def test_report_lists_known_unvisited_threads_after_failure(setup):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=1), reply(2, count=1)])
    client.replies.side_effect = RuntimeError("fixture")
    collect(setup)
    assert {ROOTS, "bili_api:v1:reply:1", "bili_api:v1:reply:2"} <= set(store.job(job["id"])["crawl_report"]["unfinished_streams"])
