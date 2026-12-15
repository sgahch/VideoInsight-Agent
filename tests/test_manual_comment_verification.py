"""Human-only verification of the current Douyin comment job, no platform traffic."""
import asyncio
import socket

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from crawler_service.store import Store

URL = "https://www.douyin.com/video/1234567890123456789"
ACCOUNT = "account:" + "a" * 32
BLOCK = "抖音要求人机验证，服务器的采集窗口无法交互。授权和已有评论已保留。可以在本机评论中心用可见窗口采集。"
OLD_ERROR = "抓取未完成（Error）。请检查登录状态、平台验证或服务器 IP 限制，已抓到的数据已保存。"


@pytest.mark.parametrize("total", [0, 17])
def test_old_douyin_browser_error_can_recover_without_claiming_a_challenge(monkeypatch, total):
    from app import comments_api as proxy
    from crawler_service import manual_verification as mv
    data = dict(platform="dy", status="partial" if total else "blocked", owner=ACCOUNT,
                message=OLD_ERROR, verification_supported=True, total=total)
    assert mv.eligible(data)
    for field, value in [("platform", "ks"), ("source", "local-browser"), ("status", "running"),
                         ("message", "抓取未完成（ValueError）。")]:
        assert not mv.eligible({**data, field: value})
    monkeypatch.setattr(proxy, "_viewer_allowed", lambda *_: True)
    result = proxy._public_job(data.copy(), request())
    assert result["can_verify"] and result["work_page_retry"]
    assert "要求人机验证" not in result["message"]
    assert ("已保存 17 条" if total else "还没有抓到评论") in result["message"]
    assert not proxy._public_job({**data, "verification_supported": False}, request()).get("can_verify")
    monkeypatch.setattr(proxy, "_viewer_allowed", lambda *_: False)
    assert not proxy._public_job(data.copy(), request()).get("can_verify")


def test_browser_errors_report_stage_and_counts_without_disclosing_details():
    from crawler_service import manual_verification as mv, worker
    class Error(Exception):
        pass
    for text, label, retry in [
        ("Page.goto: net::ERR_CONNECTION_RESET at https://test/secret", "连接被重置", True),
        ("Page.evaluate: Execution context was destroyed, secret", "页面跳转", True),
        ("BrowserType.launch: secret", "浏览器启动", False),
        ("BrowserContext.add_cookies: secret", "授权载入", False),
        ("secret", "采集浏览器", True),
    ]:
        message = worker.capture_failure(Error(text), "dy", 0)
        assert label in message and "secret" not in message and "还没有抓到评论" in message
        assert mv.eligible(dict(platform="dy", status="blocked", message=message)) is retry
    message = worker.capture_failure(RuntimeError("secret"), "bili", 4)
    assert "已保存 4 条" in message and "secret" not in message and "IP 限制" not in message


@pytest.fixture
def job(tmp_path):
    store = Store(tmp_path / "jobs.db")
    item = store.create(ACCOUNT, URL)
    store.status(item["id"], "blocked", BLOCK)
    return store, item["id"]


def request(origin="https://site.test", scheme="https"):
    return Request({"type": "http", "scheme": scheme, "path": "/", "method": "POST",
                    "query_string": b"", "headers": [(b"host", b"site.test"), (b"origin", origin.encode()),
                                                     (b"x-client-id", b"legacy")],
                    "server": ("site.test", 443), "client": ("192.0.2.1", 4024)})


@pytest.mark.parametrize("admin", [True, False])
def test_verify_retry_keeps_owner_and_uses_dedicated_channel(monkeypatch, job, admin):
    from app import comments_api as proxy, account_auth
    store, key = job
    owner = "legacy" if admin else ACCOUNT
    monkeypatch.setattr(proxy, "account_owner", lambda: None if admin else ACCOUNT)
    monkeypatch.setattr(account_auth, "account_owner", proxy.account_owner)
    monkeypatch.setattr(proxy, "admin_task_owner", lambda: ACCOUNT if admin else None)
    monkeypatch.setattr(account_auth, "login_required", lambda: True)
    monkeypatch.setattr(proxy, "prepare_account_cookies", lambda *a: None)
    # The proxy test exercises owner binding, not public DNS resolution.
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))])
    calls = []

    def service(method, path, *, params):
        calls.append((method, path, params.copy()))
        return {**store.job(key), "owner": owner, "verification_supported": True}

    monkeypatch.setattr(proxy, "service_request", service)
    assert proxy.job(key, request()).get("can_verify") is True
    proxy.action(key, "verify", request())
    assert calls[-1] == ("POST", f"/jobs/{key}/retry", {"owner": owner, "verify": True})
    for req in [request("https://evil.test"), request(""), request(scheme="http")]:
        with pytest.raises(HTTPException) as e:
            proxy.action(key, "verify", req)
        assert e.value.status_code == 403
    monkeypatch.setattr(proxy, "admin_task_owner", lambda: None)
    monkeypatch.setattr(proxy, "account_owner", lambda: None)
    monkeypatch.setattr(account_auth, "account_owner", proxy.account_owner)
    with pytest.raises(HTTPException) as e:
        proxy.action(key, "verify", request())
    assert e.value.status_code == 403


def test_private_retry_and_channel_are_bound_to_the_right_job(job, monkeypatch):
    from crawler_service import api
    store, key = job
    pending = []
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "schedule", pending.append)
    monkeypatch.setattr(api, "verify_retries", set())
    monkeypatch.setattr(api, "verification_supported", lambda: True)
    monkeypatch.setenv("COMMENT_CRAWLER_TOKEN", "offline")
    client = TestClient(api.app, headers={"Authorization": "Bearer offline"})
    path = f"/jobs/{key}"
    view = path + "/verification/view"
    params = {"owner": ACCOUNT}
    assert TestClient(api.app).post(view, params=params, json={}).status_code == 401
    assert client.post(view, params={"owner":"someone-else"}, json={}).status_code == 404
    assert client.post(view, params=params, json={}).status_code == 409
    for invalid in ({"text": "123"}, {"events": [{"kind": "down", "x": 2, "y": 0}]},
                    {"frame": "a"*32, "events": [{"kind":"script","x":0,"y":0}]}):
        assert client.post(view, params=params, json=invalid).status_code == 422
    assert client.post(path + "/retry", params={**params, "verify": True}).status_code == 202
    assert pending == [key] and key in api.verify_retries
    client.post(path + "/cancel", params=params)
    assert key not in api.verify_retries
    assert client.post(path + "/retry", params={**params, "verify": True}).status_code == 409


class FakePage:
    url = "https://www.douyin.com/"
    title_value = "验证码中间页"
    def __init__(self):
        self.events = []
        self.mouse = self
    async def title(self):
        return self.title_value
    async def evaluate(self, js):
        return [self.url, self.title_value, 800, 600]
    async def screenshot(self, **kwargs):
        return b"test-frame"
    async def move(self, x, y):
        self.events.append(("move", x, y))
    async def down(self):
        self.events.append("down")
    async def up(self):
        self.events.append("up")
    def on(self, *args):
        pass
    def remove_listener(self, *args):
        pass


def test_socketpair_waits_for_human_and_resumes_same_browser(job):
    from crawler_service import worker
    from crawler_service.manual_verification import Channel, WAITING
    store, key = job
    store.status(key, "running")
    page = FakePage()

    async def exercise():
        parent, child = socket.socketpair()
        with parent, child:
            channel = Channel(parent)
            waiting = asyncio.create_task(worker.wait_for_douyin_verification(
                None, store, key, interactive=False, page=page, verification=child))
            await asyncio.sleep(.05)
            assert store.job(key)["message"] == WAITING
            frame = await asyncio.to_thread(channel.call, {})
            assert frame["image"].startswith("data:image/jpeg;base64,")
            assert not page.events
            event = {"kind":"down", "x":.5, "y":.25}
            stale = await asyncio.to_thread(channel.call, {"frame":"b"*32,"events":[event]})
            assert not stale.get("image") and not page.events
            await asyncio.to_thread(channel.call, {"frame":frame["frame"],"events":[
                event, dict(event, kind="move", x=.6), dict(event, kind="up", x=.7)]})
            assert page.events == [("move",399.5,149.75),"down",("move",479.4,149.75),("move",559.3,149.75),"up"]
            page.title_value = "抖音"
            assert await asyncio.wait_for(waiting, 2)
            assert store.job(key)["message"] != WAITING
    asyncio.run(exercise())


@pytest.mark.parametrize("case", ["foreign", "timeout", "cancel", "during_capture"])
def test_verification_does_not_disclose_other_pages_or_lose_progress(job, case):
    from crawler_service import worker, manual_verification as mv
    store, key = job
    store.status(key, "running")
    store.save_checkpoint(key, "roots", "existing", False)
    page = FakePage()
    if case == "foreign":
        page.url = "https://www.douyin.com.other.invalid/"
    if case == "during_capture":
        async def navigate(**kwargs):
            page.title_value = "个人主页"
            return b"private"
        page.screenshot = navigate

    async def exercise():
        parent, child = socket.socketpair()
        with parent, child:
            if case == "cancel":
                store.status(key, "cancelled")
            if case == "during_capture":
                reply = await mv.View(page).handle({})
                assert not reply.get("image")
                return
            if case == "timeout":
                assert not await mv.serve(child, page, store, key, timeout=.03)
                return
            with pytest.raises(asyncio.CancelledError if case=="cancel" else worker.PlatformVerificationRequired):
                await asyncio.wait_for(worker.wait_for_douyin_verification(
                    None, store, key, interactive=False, page=page, verification=child), 2)
    asyncio.run(exercise())
    assert store.checkpoint(key, "roots")["cursor"] == "existing"
    assert not page.events


def test_timeout_includes_a_stalled_title_read(job):
    from crawler_service import manual_verification as mv
    store, key = job
    store.status(key, "running")
    page = FakePage()
    async def stuck():
        await asyncio.sleep(5)
    page.title = stuck
    async def exercise():
        left, right = socket.socketpair()
        with left, right:
            result = await asyncio.wait_for(mv.serve(right, page, store, key, timeout=.1), 1)
            assert result is False and store.job(key)["message"] != mv.WAITING
    asyncio.run(exercise())


def test_frame_invalidated_by_child_navigation():
    from crawler_service import manual_verification as mv
    page = FakePage()
    page.main_frame = object()
    async def exercise():
        view = mv.View(page)
        old = await view.handle({})
        view.navigated(object())
        resp = await view.handle({"frame":old["frame"],"events":[{"kind":"down","x":.5,"y":.5}]})
        assert resp.get("reset") and not page.events
    asyncio.run(exercise())


def test_lost_pointer_exits_instead_of_leaving_held_input(job, monkeypatch):
    from crawler_service import manual_verification as mv
    store, key = job
    store.status(key, "running")
    monkeypatch.setattr(mv, "MAX_HOLD_IDLE", .1)
    page = FakePage()
    async def exercise():
        parent, child = socket.socketpair()
        with parent, child:
            channel = mv.Channel(parent)
            running = asyncio.create_task(mv.serve(child, page, store, key))
            frame = await asyncio.to_thread(channel.call, {})
            await asyncio.to_thread(channel.call, {"frame":frame["frame"], "events":[{"kind":"down","x":.25,"y":.5}]})
            assert await asyncio.wait_for(running, 1.5) is False
            assert page.events[-1] == "down"  # never synthesize release on a new page
    asyncio.run(exercise())
