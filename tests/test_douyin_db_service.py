import asyncio
import time
import sys
import types

import pytest

from crawler_service.credentials import CredentialStore
from crawler_service import worker
from tests.test_comment_service import service


def test_douyin_import_is_write_only_db_and_expired_record_blocks_old_file(service):
    client, api, _ = service
    result = client.put("/platforms/dy/cookies", json={"content": "sessionid=synthetic-secret", "expires_at": time.time() + 60})
    assert result.status_code == 200
    vault = CredentialStore(api.STATE / "comments.db")
    assert vault.load("", "dy")["content"] == "sessionid=synthetic-secret"
    assert not (api.STATE / "cookies" / "dy.txt").exists()
    assert "synthetic-secret" not in client.get("/platforms").text
    assert client.get("/health").json()["credential_database"] is True
    vault.expire("", "dy")
    old = api.STATE / "cookies" / "dy.txt"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("sessionid=obsolete")
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    asyncio.run(worker.run(job["id"]))
    assert api.store.job(job["id"])["status"] == "needs_login"
    assert "平台 Cookies 授权" in api.store.job(job["id"])["message"]
    assert client.get("/platforms").json()[0]["authorization_status"] == "expired"


def test_account_db_authorization_does_not_fall_back_or_clear_another_account(service):
    client, api, _ = service
    a, b = "account:" + "a"*32, "account:" + "b"*32
    client.put("/platforms/dy/cookies", params={"owner": a}, json={"content": "sessionid=alice"}).raise_for_status()
    assert not client.get("/platforms", params={"owner": b}).json()[0]["cookies_configured"]
    client.delete("/platforms/dy/cookies", params={"owner": b}).raise_for_status()
    assert CredentialStore(api.STATE / "comments.db").load(a, "dy")["content"] == "sessionid=alice"


@pytest.mark.parametrize("outcome,job_status,credential_status", [
    ("missing_markers", "completed", "active"),
    ("comment_login_required", "needs_login", "expired"),
    ("managed_comment_login_required", "needs_login", "active"),
    ("network_error", "blocked", "active"),
])
def test_douyin_uses_platform_response_when_login_markers_are_missing(
    service, monkeypatch, outcome, job_status, credential_status,
):
    client, api, _ = service
    vault = CredentialStore(api.STATE/"comments.db")
    managed = outcome == "managed_comment_login_required"
    if managed:
        now = time.time()
        client.put("/platforms/dy/credential", json={
            "content": "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tsynthetic-worker\n",
            "expires_at": None, "verified_at": now, "revision": "verified-revision",
            "updated_at": now, "status": "active",
        }).raise_for_status()
    else:
        vault.save("", "dy", "sessionid=synthetic-worker")
    monkeypatch.setattr(worker, "upstream_dir", lambda: api.STATE)
    monkeypatch.setattr(worker, "runtime_status", lambda: dict(source_installed=True, playwright_installed=True, node_installed=True))
    monkeypatch.setitem(sys.modules, "config", types.ModuleType("config"))
    class Client:
        async def pong(self, **kwargs):
            if outcome == "network_error": raise ConnectionError("synthetic-secret")
            if managed:
                assert self.cookie_urls == ["https://www.douyin.com/"]
            return False

        async def get_aweme_comments(self, *args):
            if outcome.endswith("comment_login_required"):
                return {"status_code": 1, "status_msg": "请先登录后查看评论"}
            return {"status_code": 0, "comments": [
                {"cid": "one", "text": "test comment", "reply_comment_total": 0},
            ], "has_more": 0, "cursor": 0}

    original_pong = Client.pong
    class Crawler:
        async def launch_browser(self, *args): pass
        async def start(self):
            if managed:
                assert self.cookie_urls == ["https://www.douyin.com/"]
            client = Client()
            assert await client.pong()
            await client.get_aweme_all_comments("123")
    core, client = types.ModuleType("media_platform.douyin.core"), types.ModuleType("media_platform.douyin.client")
    core.DouYinCrawler, client.DouYinClient = Crawler, Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    asyncio.run(worker.run(job["id"]))
    result = api.store.job(job["id"])
    assert result["status"] == job_status
    assert result["total"] == (1 if outcome == "missing_markers" else 0)
    assert vault.public("", "dy")["status"] == credential_status
    assert "synthetic-secret" not in result["message"]
    assert Client.pong is original_pong


def test_douyin_can_wait_for_the_signed_in_account_page(service, monkeypatch):
    _, api, _ = service
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    seen = []

    class Page:
        async def goto(self, url, **options):
            seen.append(url)
            return types.SimpleNamespace(status=200)

        async def title(self):
            return "抖音"

        async def wait_for_function(self, expression, **options):
            seen.append(expression)

        async def close(self):
            seen.append("closed")

    class Context:
        async def new_page(self):
            return Page()

    assert asyncio.run(worker.check_douyin_account_page(Context(), api.store, job["id"], interactive=True))
    assert seen[0] == "https://www.douyin.com/user/self" and seen[-1] == "closed"
    assert "HasUserLogin" in seen[1]


def test_worker_uses_canonical_work_url_for_a_douyin_slides_short_link(service, monkeypatch):
    from app import media_urls

    _, api, _ = service
    short = "https://v.douyin.com/slide-test"
    canonical = "https://www.douyin.com/video/7713289945494775266"
    CredentialStore(api.STATE / "comments.db").save("", "dy", "sessionid=synthetic-worker")
    monkeypatch.setattr(worker, "upstream_dir", lambda: api.STATE)
    monkeypatch.setattr(worker, "runtime_status", lambda: dict(source_installed=True, playwright_installed=True, node_installed=True))
    config = types.ModuleType("config")
    monkeypatch.setitem(sys.modules, "config", config)
    resolutions = []
    def resolve(url):
        resolutions.append(url)
        return canonical
    monkeypatch.setattr(media_urls, "resolve_local_douyin_short_url", resolve)

    class Client:
        async def pong(self):
            return True

    class Crawler:
        async def launch_browser(self, *args):
            pass

        async def start(self):
            assert config.DY_SPECIFIED_ID_LIST == [canonical]

    core, client = types.ModuleType("media_platform.douyin.core"), types.ModuleType("media_platform.douyin.client")
    core.DouYinCrawler, client.DouYinClient = Crawler, Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    job = api.store.create("owner", short)
    asyncio.run(worker.run(job["id"]))
    assert resolutions == [short]
    assert api.store.job(job["id"])["url"] == short


def test_browser_temp_permission_error_keeps_login_and_explains_local_repair(service, monkeypatch):
    _, api, _ = service
    vault = CredentialStore(api.STATE / "comments.db")
    vault.save("", "dy", "sessionid=synthetic-worker")
    monkeypatch.setattr(worker, "upstream_dir", lambda: api.STATE)
    monkeypatch.setattr(worker, "runtime_status", lambda: dict(source_installed=True, playwright_installed=True, node_installed=True))
    monkeypatch.setitem(sys.modules, "config", types.ModuleType("config"))
    class Client:
        async def pong(self, **kwargs): return True
    class Crawler:
        async def launch_browser(self, *args): pass
        async def start(self):
            raise RuntimeError("BrowserType.launch: EPERM: operation not permitted, mkdtemp 'private-path/synthetic-secret'")
    core, client = types.ModuleType("media_platform.douyin.core"), types.ModuleType("media_platform.douyin.client")
    core.DouYinCrawler, client.DouYinClient = Crawler, Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    asyncio.run(worker.run(job["id"]))
    result = api.store.job(job["id"])
    assert result["status"] == "blocked"
    assert "临时目录" in result["message"] and "restart.bat" in result["message"]
    assert "已有登录授权保留" in result["message"]
    assert "private-path" not in result["message"] and "synthetic-secret" not in result["message"]
    assert vault.public("", "dy")["status"] == "active"


@pytest.mark.parametrize("outcome", ["unavailable", "confirmed", "unconfirmed", "managed", "managed-interactive"])
def test_verification_page_does_not_expire_login_and_local_user_can_complete_it(service, monkeypatch, outcome):
    manual_completed = outcome in {"confirmed", "unconfirmed", "managed-interactive"}
    client, api, _ = service
    vault = CredentialStore(api.STATE / "comments.db")
    if outcome in {"managed", "managed-interactive"}:
        now = time.time()
        client.put("/platforms/dy/credential", json={
            "content": "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tsynthetic-worker\n",
            "expires_at": None, "verified_at": now, "revision": "verified-revision",
            "updated_at": now, "status": "active",
        }).raise_for_status()
    else:
        vault.save("", "dy", "sessionid=synthetic-worker")
    monkeypatch.setattr(worker, "upstream_dir", lambda: api.STATE)
    monkeypatch.setattr(worker, "runtime_status", lambda: dict(source_installed=True, playwright_installed=True, node_installed=True))
    monkeypatch.setattr(worker.sys, "platform", "linux" if outcome == "unavailable" else "win32")
    config = types.ModuleType("config")
    monkeypatch.setitem(sys.modules, "config", config)
    observed = {"manual": False, "pong": False, "closed": False, "focused": False, "refreshed": False}
    class Page:
        async def title(self): return "抖音" if observed["manual"] else "验证码中间页"
        async def bring_to_front(self): observed["focused"] = True
        async def goto(self, url, *, wait_until="load"): observed["initial_wait"] = wait_until
    class Client:
        playwright_page = Page()
        async def pong(self, **kwargs):
            observed["pong"] = True
            return observed["manual"] and outcome in {"confirmed", "managed-interactive"}
        async def update_cookies(self, browser_context):
            assert browser_context is Crawler.browser_context and observed["manual"]
            observed["refreshed"] = True
    class Context:
        async def add_cookies(self, _): pass
        async def new_page(self): return Page()
        async def close(self): observed["closed"] = True
    class Crawler:
        browser_context = Context()
        async def launch_browser(self, *args): return self.browser_context
        async def start(self):
            client = Client()
            if outcome == "managed-interactive":
                await self.launch_browser(object())
                client.playwright_page = await self.browser_context.new_page()
                await client.playwright_page.goto("https://www.douyin.com/")
                await client.pong(browser_context=self.browser_context)
            else:
                await client.pong()
    async def complete_verification(delay):
        # The browser is external; simulate the user's action only after the task asks for it.
        current = api.store.job(job["id"])
        assert current["status"] == "running" and "手动" in current["message"]
        observed["manual"] = True
    monkeypatch.setattr(worker.asyncio, "sleep", complete_verification)
    core, client = types.ModuleType("media_platform.douyin.core"), types.ModuleType("media_platform.douyin.client")
    core.DouYinCrawler, client.DouYinClient = Crawler, Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    api.store.status(job["id"], "running")
    if outcome == "managed-interactive":
        asyncio.run(worker.run(job["id"], interactive=True))
        assert not config.HEADLESS and observed["focused"] and observed["refreshed"]
        assert observed["initial_wait"] == "domcontentloaded"
    else:
        asyncio.run(worker.run(job["id"]))
    result = api.store.job(job["id"])
    assert result["status"] == "blocked"  # No comment pager in this browser-boundary fixture.
    assert vault.public("", "dy")["status"] == "active"
    assert observed["closed"]
    assert observed["pong"] is manual_completed
    if not manual_completed:
        assert "验证" in result["message"] and "过期" not in result["message"]
    if outcome == "unavailable":
        assert "服务器的采集窗口" in result["message"]
    if outcome == "managed":
        assert "在采集窗口完成验证" in result["message"]


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
def test_manual_verification_wait_is_bounded_and_respects_cancel(service, monkeypatch, stop):
    _, api, _ = service
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    calls = []
    class Page:
        async def bring_to_front(self): pass
        async def title(self):
            calls.append(1)
            if stop == "cancel" and len(calls) == 2:
                api.store.status(job["id"], "cancelled")
            return "验证码中间页"
    moments = iter((0, 181)) if stop == "timeout" else iter((0, 1))
    monkeypatch.setattr(worker.asyncio, "get_running_loop", lambda: types.SimpleNamespace(time=lambda: next(moments)))
    expected = worker.PlatformVerificationRequired if stop == "timeout" else asyncio.CancelledError
    with pytest.raises(expected):
        asyncio.run(worker.wait_for_douyin_verification(types.SimpleNamespace(playwright_page=Page()), api.store, job["id"], interactive=True))
    assert len(calls) == 2
    if stop == "cancel":
        assert api.store.job(job["id"])["status"] == "cancelled"


@pytest.mark.parametrize('already_present', [False, True])
def test_browser_launch_preserves_caller_args_and_adds_automation_flag_once(service, monkeypatch, already_present):
    _, api, _ = service
    CredentialStore(api.STATE / 'comments.db').save('', 'dy', 'sessionid=synthetic-worker')
    monkeypatch.setattr(worker, 'upstream_dir', lambda: api.STATE)
    monkeypatch.setattr(worker, 'runtime_status', lambda: dict(source_installed=True, playwright_installed=True, node_installed=True))
    monkeypatch.setattr(worker, 'browser_options', lambda: {'channel': 'msedge'})
    monkeypatch.setitem(sys.modules, 'config', types.ModuleType('config'))
    flag = '--disable-blink-features=AutomationControlled'
    args = ['--custom-flag'] + ([flag] if already_present else [])
    original_args = list(args)
    launches = []
    class Context:
        async def add_cookies(self, entries): pass
        async def new_page(self): pass
        async def close(self): pass
    class BrowserType:
        async def launch(self, **options):
            launches.append(options)
            return Context()
    class Client:
        async def pong(self, **kwargs): return True
    class Crawler:
        async def launch_browser(self, chromium):
            return await chromium.launch(args=args, headless=True, channel='caller-channel')
        async def start(self):
            self.browser_context = await self.launch_browser(BrowserType())
    core, client = types.ModuleType('media_platform.douyin.core'), types.ModuleType('media_platform.douyin.client')
    core.DouYinCrawler, client.DouYinClient = Crawler, Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    job = api.store.create('owner', 'https://www.douyin.com/video/123')
    asyncio.run(worker.run(job['id']))
    assert len(launches) == 1
    assert launches[0]['args'] == ['--custom-flag', flag]
    assert launches[0]['channel'] == 'msedge'
    assert launches[0]['headless'] is True
    assert args == original_args
