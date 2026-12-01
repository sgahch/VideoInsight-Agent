import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from crawler_service.credentials import CredentialStore
from app.comment_login import LoginManager


def test_login_panel_uses_owned_page_session_and_opens_only_once(tmp_path):
    from app.comment_login import TemporaryDouyinBrowser
    browser = TemporaryDouyinBrowser(tmp_path)
    calls = []
    def call(method, params=None, **kwargs):
        calls.append((method, params, kwargs))
        if method == "Target.attachToTarget": return {"sessionId": "owned-page"}
        if method == "Runtime.evaluate": return {"result": {"value": True}}
        return {}
    browser.call = call
    browser._show_login("owned-target")
    browser._show_login("owned-target")
    assert [c[0] for c in calls] == ["Target.attachToTarget", "Runtime.evaluate", "Target.detachFromTarget"]
    assert calls[1][2] == {"session_id": "owned-page"}
    assert "登录" in calls[1][1]["expression"]


def test_browser_transport_routes_page_commands_without_changing_browser_commands(tmp_path):
    import json
    from local_helper.core import DedicatedBrowser
    commands = []
    class Socket:
        def send(self, data): commands.append(json.loads(data))
        def recv(self): return json.dumps({"id": commands[-1]["id"], "result": {"ok": True}})
    browser = DedicatedBrowser(tmp_path)
    browser.ws = Socket()
    assert browser.call("Runtime.evaluate", {"expression": "1"}, session_id="page")["ok"]
    assert commands[-1]["sessionId"] == "page"
    browser.call("Storage.getCookies")
    assert "sessionId" not in commands[-1]


def test_optional_login_panel_failure_does_not_stop_cookie_capture(tmp_path):
    from app.comment_login import TemporaryDouyinBrowser
    browser = TemporaryDouyinBrowser(tmp_path)
    stage = {"ready": False, "attempts": 0}
    def call(method, params=None):
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "owned", "browserContextId": "private", "url": "https://www.douyin.com/user/self"}]}
        return {"cookies": [{"name": "sessionid", "value": "synthetic", "domain": ".douyin.com"}] if stage["ready"] else []}
    browser.call = call
    def unavailable(target):
        stage["attempts"] += 1
        raise TimeoutError("Synthetic page timeout")
    browser._show_login = unavailable
    assert browser.cookies() == []
    assert browser.cookies() == []
    stage["ready"] = True
    assert browser.cookies()[0]["value"] == "synthetic"
    assert stage["attempts"] == 1


def test_already_logged_in_window_captures_without_opening_scan_panel(tmp_path):
    from app.comment_login import TemporaryDouyinBrowser
    browser = TemporaryDouyinBrowser(tmp_path)
    def call(method, params=None):
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "owned", "browserContextId": "private", "url": "https://www.douyin.com/user/self"}]}
        assert method == "Storage.getCookies", "An authenticated window must not open the scan panel"
        assert params == {"browserContextId": "private"}
        return {"cookies": [{"name": "sessionid", "value": "existing-login", "domain": ".douyin.com", "httpOnly": True}]}
    browser.call = call
    assert browser.cookies() == [{"name": "sessionid", "value": "existing-login", "domain": ".douyin.com", "httpOnly": True}]


def test_transient_cdp_timeout_retries_within_same_window(tmp_path):
    import websocket
    from local_helper.core import HelperError
    browser = Browser()
    attempts = []
    def cookies():
        attempts.append(1)
        if len(attempts) == 1:
            try: raise websocket.WebSocketTimeoutException("synthetic timeout")
            except websocket.WebSocketTimeoutException:
                raise HelperError("Synthetic browser busy") from None
        return Browser().cookies()
    browser.cookies = cookies
    manager = LoginManager(browser_factory=lambda: browser, interval=.001)
    started = manager.start("alice", CredentialStore(tmp_path/"db.sqlite"), lambda *a: None, lambda: True)
    assert wait(manager, started["session_id"], "alice", {"confirmed", "failed"})["status"] == "confirmed"
    assert len(attempts) == 2 and browser.closed


def wait(manager, sid, owner, states):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = manager.status(sid, owner)
        if result["status"] in states:
            return result
        time.sleep(0.005)
    raise AssertionError(result)


class Browser:
    def __init__(self):
        self.closed = False
    def open(self, cancelled):
        pass
    def cookies(self):
        return [{"name": "sessionid", "value": "synthetic=private", "domain": ".douyin.com", "expires": time.time()+60}]
    def close(self):
        self.closed = True


def test_remote_scan_reports_phone_confirmation_without_showing_the_old_qr(tmp_path, monkeypatch):
    from app.remote_qr import PNG_PREFIX

    qr = PNG_PREFIX + "synthetic"
    stage = {"state": {"verification": True, "code_only_verification": True}, "initial_reads": 0}
    initial_read, returned_to_qr = threading.Event(), threading.Event()

    class ScanBrowser(Browser):
        def open(self):
            pass

        def state(self):
            if stage["state"].get("code_only_verification"):
                stage["initial_reads"] += 1
                if stage["initial_reads"] == 2:
                    initial_read.set()
            if "returned" in stage:
                stage["returned"] += 1
                if stage["returned"] == 2:
                    returned_to_qr.set()
            return stage["state"]

        def cookies(self):
            return []

    monkeypatch.setattr("app.comment_login.BrowserConnection", lambda _: ScanBrowser())
    manager = LoginManager(interval=.005)
    vault = CredentialStore(tmp_path / "db.sqlite")
    sid = manager.start("alice", vault, lambda *_: None, lambda: True,
                        remote_browser_url="http://private-browser:9222")["session_id"]
    try:
        assert initial_read.wait(1)
        assert manager.status(sid, "alice")["status"] == "waiting"
        stage["state"] = {"image": qr}
        until = time.monotonic() + 1
        while manager.status(sid, "alice").get("qr_image_url") != qr:
            assert time.monotonic() < until, "No QR was displayed"
            time.sleep(.005)
        stage["state"] = {"scanned": True}
        scanned = wait(manager, sid, "alice", {"verifying"})
        assert "手机抖音" in scanned["message"] and "qr_image_url" not in scanned
        stage.update(state={"image": qr}, returned=0)
        assert returned_to_qr.wait(1)
        pending = manager.status(sid, "alice")
        assert pending["status"] == "verifying" and "qr_image_url" not in pending
        assert vault.load("alice", "dy") is None
    finally:
        manager.cancel(sid, "alice")


def test_remote_frame_request_does_not_block_cancelling_the_same_login(tmp_path, monkeypatch):
    capturing, release = threading.Event(), threading.Event()

    class SlowFrameBrowser(Browser):
        def open(self):
            pass

        def cookies(self):
            return []

        def state(self):
            return {}

        def login_frame(self):
            capturing.set()
            assert release.wait(3)
            return {"image": "private frame"}

    monkeypatch.setattr("app.comment_login.BrowserConnection", lambda _: SlowFrameBrowser())
    manager = LoginManager(interval=.005)
    sid = manager.start("alice", CredentialStore(tmp_path / "db.sqlite"), lambda *_: None, lambda: True,
                        remote_browser_url="http://private-browser:9222")["session_id"]
    wait(manager, sid, "alice", {"waiting"})
    with ThreadPoolExecutor(max_workers=2) as executor:
        frame = executor.submit(manager.view, sid, "alice")
        try:
            assert capturing.wait(1)
            cancelled = executor.submit(manager.cancel, sid, "alice").result(timeout=.75)
            assert cancelled["status"] == "cancelled"
        finally:
            release.set()
        with pytest.raises(HTTPException) as exc:
            frame.result(timeout=1)
        assert exc.value.status_code == 409


@pytest.mark.parametrize("remote", [False, True])
def test_douyin_sms_verification_holds_the_window_and_defers_saving(tmp_path, monkeypatch, remote):
    verified = threading.Event()

    class VerificationBrowser(Browser):
        def open(self, cancelled=None):
            pass

        def state(self):
            return {"verification": not verified.is_set(), "authenticated": verified.is_set()}

        login_state = state

    browser = VerificationBrowser()
    monkeypatch.setattr("app.comment_login.BrowserConnection", lambda _: browser)
    vault = CredentialStore(tmp_path / "db.sqlite")
    saved = []
    manager = LoginManager(browser_factory=lambda: browser, interval=0.005)
    sid = manager.start("alice", vault, lambda *args: saved.append(args), lambda: True,
                        remote_browser_url="http://private-browser:9222" if remote else None)["session_id"]
    try:
        pending = wait(manager, sid, "alice", {"verifying", "confirmed", "failed"})
        assert pending["status"] == "verifying" and not pending["completed"]
        assert "验证码" in pending["message"]
        assert ("手机抖音" if remote else "抖音窗口") in pending["message"]
        assert not browser.closed and vault.load("alice", "dy") is None and not saved
        verified.set()
        assert wait(manager, sid, "alice", {"confirmed"})["completed"]
        assert browser.closed and len(saved) == 1
        assert vault.load("alice", "dy")["content"] == "sessionid=synthetic=private"
    finally:
        manager.cancel(sid, "alice")


def test_local_sms_state_prefers_owned_passport_popup(tmp_path, monkeypatch):
    from app import comment_login
    browser = comment_login.TemporaryDouyinBrowser(tmp_path)
    browser.call = lambda method: {"targetInfos": [
        {"type": "page", "targetId": "main", "url": "https://www.douyin.com/user/self"},
        {"type": "page", "targetId": "outside", "url": "https://douyin.com.example.invalid/"},
        {"type": "page", "targetId": "passport", "url": "https://passport.douyin.com/verify"},
    ]}
    def page_value(_, target_id, expression):
        assert target_id != "outside"
        return {"verification": True} if target_id == "passport" else {"image": "test"}
    monkeypatch.setattr(comment_login, "_target_page_value", page_value)
    assert browser.login_state()["verification"] is True


def test_confirmation_rechecks_for_a_challenge_opened_during_cookie_read(tmp_path):
    required, verified = threading.Event(), threading.Event()

    class LateChallengeBrowser(Browser):
        def cookies(self):
            required.set()
            return super().cookies()

        def login_state(self):
            return {"verification": required.is_set() and not verified.is_set(), "authenticated": verified.is_set()}

    browser = LateChallengeBrowser()
    vault = CredentialStore(tmp_path / "db.sqlite")
    manager = LoginManager(browser_factory=lambda: browser, interval=0.005)
    sid = manager.start("alice", vault, lambda *args: None, lambda: True)["session_id"]
    try:
        pending = wait(manager, sid, "alice", {"verifying", "confirmed"})
        assert pending["status"] == "verifying" and vault.load("alice", "dy") is None
        verified.set()
        assert wait(manager, sid, "alice", {"confirmed"})["completed"]
    finally:
        manager.cancel(sid, "alice")


def test_scan_saves_to_private_db_syncs_and_cleans_without_exposing_cookie(tmp_path):
    vault, browser, synced = CredentialStore(tmp_path/"account.db"), Browser(), []
    manager = LoginManager(browser_factory=lambda: browser, interval=0)
    result = manager.start("alice", vault, lambda content, expiry: synced.append((content, expiry)), lambda: True)
    done = wait(manager, result["session_id"], "alice", {"confirmed", "failed"})
    assert done["status"] == "confirmed" and done["completed"]
    assert vault.load("alice", "dy")["content"] == "sessionid=synthetic=private"
    assert synced[0][0] == "sessionid=synthetic=private"
    assert browser.closed
    assert "synthetic" not in str(done)
    assert not list(tmp_path.rglob("*.txt"))
    with pytest.raises(HTTPException) as error:
        manager.status(result["session_id"], "bob")
    assert error.value.status_code == 404


def test_waiting_session_shows_its_qr_only_until_confirmation(tmp_path):
    ready = threading.Event()
    image = "data:image/png;base64,iVBORw0KGgo="
    class ScanningBrowser(Browser):
        def cookies(self):
            return super().cookies() if ready.is_set() else []

        def qr_image(self):
            return image

    manager = LoginManager(browser_factory=ScanningBrowser, interval=.005)
    sid = manager.start("alice", CredentialStore(tmp_path/"db.sqlite"), lambda *args: None, lambda: True)["session_id"]
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            active_session = manager.status(sid, "alice")
            if active_session.get("qr_image_url"):
                break
            time.sleep(.005)
        assert active_session.get("qr_image_url") == image
        with pytest.raises(HTTPException) as error:
            manager.status(sid, "bob")
        assert error.value.status_code == 404
    finally:
        ready.set()
    completed = wait(manager, sid, "alice", {"confirmed"})
    assert not completed.get("qr_image_url")


def test_sync_failure_keeps_db_and_can_retry_without_another_scan(tmp_path):
    vault = CredentialStore(tmp_path/"account.db")
    manager = LoginManager(browser_factory=Browser, interval=0)
    def offline(*args):
        raise HTTPException(503, "private-token")
    result = manager.start("alice", vault, offline, lambda: True)
    done = wait(manager, result["session_id"], "alice", {"sync_failed", "failed"})
    assert done["status"] == "sync_failed" and not done["completed"]
    assert vault.load("alice", "dy")
    assert "private-token" not in str(done)
    assert manager.sync("alice", vault, lambda *args: None)["completed"]


def test_cancel_and_revocation_prevent_late_save(tmp_path):
    gate = threading.Event()
    browser = Browser()
    def cookies():
        gate.wait(2)
        return Browser().cookies()
    browser.cookies = cookies
    vault = CredentialStore(tmp_path/"account.db")
    manager = LoginManager(browser_factory=lambda: browser, interval=0)
    result = manager.start("alice", vault, lambda *a: pytest.fail("Cancelled sync"), lambda: True)
    manager.cancel(result["session_id"], "alice")
    gate.set()
    wait(manager, result["session_id"], "alice", {"cancelled"})
    deadline = time.monotonic()+2
    while not browser.closed and time.monotonic()<deadline:
        time.sleep(.005)
    assert browser.closed and not vault.public("alice", "dy")["stored"]


def test_changed_account_and_timeout_do_not_save(tmp_path):
    vault = CredentialStore(tmp_path/"account.db")
    manager = LoginManager(browser_factory=Browser, interval=0)
    result = manager.start("alice", vault, lambda *a: pytest.fail("Revoked sync"), lambda: False)
    assert wait(manager, result["session_id"], "alice", {"cancelled"})["status"] == "cancelled"
    assert not vault.public("alice", "dy")["stored"]


def test_duplicate_login_reuses_active_session_and_releases_window_on_expiry(tmp_path):
    class Empty(Browser):
        def cookies(self): return []
    browser = Empty()
    manager = LoginManager(browser_factory=lambda: browser, interval=.01, ttl=.1)
    vault = CredentialStore(tmp_path/"account.db")
    a = manager.start("alice", vault, lambda *a: None, lambda: True)
    b = manager.start("alice", vault, lambda *a: None, lambda: True)
    assert a["session_id"] == b["session_id"]
    assert wait(manager, a["session_id"], "alice", {"expired"})["status"] == "expired"
    assert browser.closed


def test_bilibili_scan_validates_then_syncs_to_comment_service(tmp_path, monkeypatch):
    import app.comment_login as module
    monkeypatch.setattr(module, "bilibili_cookie_valid", lambda content: content == "SESSDATA=ok")
    class BiliBrowser(Browser):
        def cookies(self):
            return [{"name": "SESSDATA", "value": "ok", "domain": ".bilibili.com", "expires": time.time()+60}]
    synced = []
    manager = LoginManager(browser_factory=lambda: BiliBrowser(), interval=0)
    result = manager.start("alice", None, lambda content, expiry: synced.append((content, expiry)), lambda: True, platform="bili")
    done = wait(manager, result["session_id"], "alice", {"confirmed", "failed"})
    assert done["status"] == "confirmed" and done["completed"]
    assert synced[0][0] == "SESSDATA=ok"
    assert synced[0][1] is None


def test_bilibili_rejects_non_bilibili_cookies_and_invalid_sessdata(tmp_path, monkeypatch):
    import app.comment_login as module
    monkeypatch.setattr(module, "bilibili_cookie_valid", lambda content: False)
    synced = []
    manager = LoginManager(browser_factory=Browser, interval=.01, ttl=.05)
    result = manager.start("alice", None, lambda *a: synced.append(1), lambda: True, platform="bili")
    assert wait(manager, result["session_id"], "alice", {"expired"})["status"] == "expired"
    assert not synced


def test_bilibili_start_names_bilibili_window_not_douyin(tmp_path):
    manager = LoginManager(browser_factory=lambda: Browser(), interval=.01, ttl=.05)
    result = manager.start("alice", None, lambda *a: None, lambda: True, platform="bili")
    assert result["message"] == "正在打开B站登录窗口…"


def test_douyin_start_names_douyin_window(tmp_path):
    manager = LoginManager(browser_factory=lambda: Browser(), interval=.01, ttl=.05)
    result = manager.start("alice", None, lambda *a: None, lambda: True)
    assert result["message"] == "正在打开抖音登录窗口…"


def test_bilibili_browser_home_is_under_comment_login_data_dir(tmp_path):
    """B站扫码窗口的临时目录必须落在应用数据目录，不能落在 LOCALAPPDATA 助手目录。

    回归场景：LOCALAPPDATA\\VideoInsight\\LoginHelper 在受限环境下不可写，
    mkdtemp 的无界重试会把登录会话卡死在「正在打开…」状态。
    """
    import app.comment_login as module
    vault = CredentialStore(tmp_path / "account.db")
    manager = LoginManager()
    session = module.Session("s1", "alice", time.monotonic() + 60, platform="bili")
    factory = manager._browser_factory(session, vault)
    browser = factory()
    assert isinstance(browser, module.TemporaryBilibiliBrowser)
    assert browser.home == vault.path.parent / "comment-login"
