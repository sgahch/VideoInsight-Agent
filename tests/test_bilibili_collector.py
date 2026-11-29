"""Offline integration of the reused Bilibili scraper with persistent jobs."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from crawler_service import bilibili_collector as bili
from crawler_service.store import Store


def reply(cid, *, parent=0, count=0):
    return {"rpid": cid, "parent": parent, "rcount": count, "like": 9,
            "ctime": 1700000000, "member": {"uname": "观众"},
            "content": {"message": "中文,\n评论", "pictures": [{"img_src": "https://i0.hdslb.com/a.jpg"}]}}


def page(rows, *, end=True, offset="", pinned=None):
    return {"replies": rows, "top_replies": pinned or [],
            "cursor": {"is_end": end, "pagination_reply": {"next_offset": offset}}}


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "comments.db")
    job = store.create("owner", "https://www.bilibili.com/video/BV1nnsS6uEf2/", engine="bilibili_api")
    store.status(job["id"], "running")
    client = type("Client", (), {})()
    client.validate = AsyncMock(return_value=True)
    client.info = AsyncMock(return_value={"aid": 123, "title": "示例"})
    client.roots = AsyncMock(return_value=page([]))
    client.replies = AsyncMock()
    return store, job, client


def collect(setup):
    store, job, client = setup
    return asyncio.run(bili.BilibiliCollector(store, job, client, interval=0).run())


def test_time_cursor_pinned_dedup_and_pictures(setup):
    store, job, client = setup
    client.roots.side_effect = [page([reply(1)], end=False, offset="second", pinned=[reply(9), reply(1)]),
                               page([reply(2)])]
    collect(setup)
    assert [(c.args[1], c.args[2]) for c in client.roots.await_args_list] == [
        ("time", ""), ("time", "second")]
    rows = store.comments(job["id"])
    assert {r["comment_id"] for r in rows} == {"1", "2", "9"}
    assert rows[0]["content"] == "中文,\n评论"
    assert rows[0]["pictures"] == ["https://i0.hdslb.com/a.jpg"]
    assert store.job(job["id"])["status"] == "completed"


def test_reply_failure_saves_and_retry_resumes_without_skipping_root(setup):
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=3)])
    client.replies.side_effect = [
        {"replies": [reply(10, parent=1), reply(11, parent=10)], "page": {"num": 1, "count": 3, "size": 2}},
        RuntimeError("SESSDATA=secret"),
    ]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert store.job(job["id"])["total"] == 3
    assert "secret" not in store.job(job["id"])["message"]
    assert not store.checkpoint(job["id"], "bili_api:v1:roots:time")["done"]
    client.replies.reset_mock()
    client.replies.side_effect = None
    client.replies.return_value = {"replies": [reply(12, parent=1)], "page": {"num": 2, "count": 3, "size": 2}}
    store.status(job["id"], "running")
    collect(setup)
    assert client.replies.await_args.args == (123, "1", 2)
    assert store.job(job["id"])["status"] == "completed"
    assert store.job(job["id"])["total"] == 4
    child = next(r for r in store.comments(job["id"]) if r["comment_id"] == "11")
    assert child["parent_comment_id"] == "10" and child["root_comment_id"] == "1"


@pytest.mark.parametrize("broken", [
    {}, {"replies": [], "cursor": {}},
    page([reply(1)], end=False),
    {"replies": "invalid", "cursor": {"is_end": True}},
])
def test_malformed_pages_never_complete(setup, broken):
    store, job, client = setup
    client.roots.return_value = broken
    collect(setup)
    assert store.job(job["id"])["status"] in {"blocked", "partial"}


def test_stalled_cursor_stops_and_keeps_rows(setup):
    store, job, client = setup
    client.roots.side_effect = [page([reply(1)], end=False, offset="same"),
                               page([reply(1)], end=False, offset="same"), page([])]
    collect(setup)
    assert client.roots.await_count == 2
    assert store.job(job["id"])["status"] == "partial"


def test_repeated_cursor_stops_even_with_new_comments(setup):
    store, job, client = setup
    client.roots.side_effect = [page([reply(1)], end=False, offset="same"),
                               page([reply(2)], end=False, offset="same"), page([reply(3)]), page([])]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert client.roots.await_count == 2
    assert store.job(job["id"])["roots"] == 2


def test_offset_limit_stops_without_other_sort_or_retry(setup):
    store, job, client = setup
    error = RuntimeError("max offset exceeded")
    error.code = -400
    client.roots.side_effect = [error, page([reply(2)])]
    collect(setup)
    assert client.roots.await_count == 1
    assert store.job(job["id"])["status"] == "blocked"
    assert "上限" in store.job(job["id"])["message"]


def test_expired_login_does_not_request_video_or_comments(setup):
    store, job, client = setup
    client.validate.return_value = False
    collect(setup)
    client.roots.assert_not_awaited()
    client.info.assert_not_awaited()
    assert store.job(job["id"])["status"] == "needs_login"


def test_cancellation_keeps_current_page_without_advancing(setup):
    store, job, client = setup
    async def cancel(*args):
        store.status(job["id"], "cancelled")
        return page([reply(1)], end=False, offset="next")
    client.roots.side_effect = cancel
    collect(setup)
    assert client.roots.await_count == 1
    assert store.job(job["id"])["status"] == "cancelled"
    assert store.job(job["id"])["total"] == 1
    assert store.checkpoint(job["id"], "bili_api:v1:roots:time")["cursor"] is None


def test_empty_ended_pages_are_valid(setup):
    store, job, client = setup
    collect(setup)
    assert store.job(job["id"])["status"] == "completed"
    assert store.job(job["id"])["total"] == 0


def test_done_thread_is_reverified_on_resume_when_content_is_replaced(setup):
    """上一轮完成的楼层，重跑时若平台侧发生同 rcount 的删+增替换，必须重新采集。"""
    store, job, client = setup
    client.roots.return_value = page([reply(1, count=3), reply(2, count=3)])
    client.replies.side_effect = [
        {"replies": [reply(10, parent=1), reply(11, parent=1), reply(12, parent=1)],
         "page": {"num": 1, "count": 3, "size": 3}},
        RuntimeError("network"),  # R2 失败，本轮 partial
    ]
    collect(setup)
    assert store.job(job["id"])["status"] == "partial"
    assert {r["comment_id"] for r in store.comments(job["id"]) if r["root_comment_id"] == "1"} == {"10", "11", "12"}
    # 重跑：R1 的 10 被平台删除、20 新增（rcount 不变），R2 正常
    client.replies.reset_mock()
    client.replies.side_effect = [
        {"replies": [reply(20, parent=1), reply(11, parent=1), reply(12, parent=1)],
         "page": {"num": 1, "count": 3, "size": 3}},
        {"replies": [reply(21, parent=2), reply(22, parent=2), reply(23, parent=2)],
         "page": {"num": 1, "count": 3, "size": 3}},
    ]
    store.status(job["id"], "running")
    collect(setup)
    final = store.job(job["id"])
    assert final["status"] == "partial", "同 rcount 的替换必须被察觉，不能按完成收尾"
    ids = {r["comment_id"] for r in store.comments(job["id"]) if r["root_comment_id"] == "1"}
    assert "20" in ids, "新回复必须被重新采集"
    assert "10" in ids, "已删回复保留在库中并如实标记差额，不做静默删除"


def test_cookie_parser_preserves_equals_and_optional_keys():
    values = bili.parse_cookie_str("SESSDATA=a=b; bili_jct=csrf; DedeUserID=123; buvid3=browser")
    assert values["sessdata"] == "a=b"
    assert values["bili_jct"] == "csrf"
    assert values["buvid4"] is None


def test_worker_routes_bili_before_mediacrawler_preflight(monkeypatch, tmp_path):
    from crawler_service import worker
    from crawler_service.cookie_storage import cookie_path
    monkeypatch.setenv("COMMENT_CRAWLER_STATE", str(tmp_path))
    store = Store(tmp_path / "comments.db")
    account = "account:" + "a" * 32
    job = store.create(account, "https://www.bilibili.com/video/BV1nnsS6uEf2/", engine="bilibili_api")
    path = cookie_path(tmp_path, "bili", account)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("SESSDATA=fixture", encoding="utf-8")
    run = AsyncMock()
    monkeypatch.setattr(bili, "run", run)
    monkeypatch.setattr(worker, "runtime_status", lambda: pytest.fail("B站不应检查 MediaCrawler"))
    asyncio.run(worker.run(job["id"]))
    assert run.await_args.args[1:] == (job, "SESSDATA=fixture")
