from __future__ import annotations

from dataclasses import replace
import os
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import comments_api, cookies, local_login, main, platform_cookies_api, platform_popup_login
from crawler_service.credentials import CredentialStore
from local_helper import core as helper_core
from local_helper import plain_browser
from tests.test_local_login import A, B, setup


def _sample_cdp_cookies(platform: str) -> list[dict]:
    future = int(time.time()) + 3600
    if platform == "ks":
        return [
            {"name": "kuaishou.server.web_st", "value": "ks-synth-token", "domain": ".kuaishou.com", "path": "/", "secure": True, "httpOnly": True, "expires": future},
            {"name": "other", "value": "ignored", "domain": ".example.com", "path": "/", "secure": False, "httpOnly": False, "expires": future},
        ]
    if platform == "dy":
        return [
            {"name": "sessionid", "value": "dy-synth-session", "domain": ".douyin.com", "path": "/", "secure": True, "httpOnly": True, "expires": future},
            {"name": "noise_semi", "value": "a;b", "domain": ".douyin.com", "path": "/", "secure": False, "httpOnly": False, "expires": future},
            {"name": "noise_utf8", "value": "中文", "domain": ".douyin.com", "path": "/", "secure": False, "httpOnly": False, "expires": future},
        ]
    if platform == "bili":
        return [
            {"name": "SESSDATA", "value": "bili-synth-sess", "domain": ".bilibili.com", "path": "/", "secure": True, "httpOnly": True, "expires": future},
            {"name": "bili_jct", "value": "bili-csrf", "domain": ".bilibili.com", "path": "/", "secure": False, "httpOnly": False, "expires": -1},
        ]
    if platform == "youtube":
        return [
            {"name": "LOGIN_INFO", "value": "yt-synth-login", "domain": ".youtube.com", "path": "/", "secure": True, "httpOnly": True, "expires": future},
            {"name": "SAPISID", "value": "google-synth-sapisid", "domain": ".google.com", "path": "/", "secure": True, "httpOnly": False, "expires": future},
        ]
    raise AssertionError(platform)


def test_plain_browser_stage1_has_no_cdp_or_incognito_and_stage2_is_loopback_headless(tmp_path):
    session = plain_browser.PlainBrowserLoginSession("youtube", tmp_path)
    profile = tmp_path / "sessions" / "popup-abc"
    plain_args = session.plain_arguments("msedge.exe", profile)
    assert not any("remote-debugging" in arg for arg in plain_args)
    assert "--incognito" not in plain_args
    assert f"--user-data-dir={profile}" in plain_args
    assert "accounts.google.com" in plain_args[-1]

    headless_args = session.headless_arguments("msedge.exe", profile)
    assert "--headless=new" in headless_args
    assert "--remote-debugging-port=0" in headless_args
    assert "--remote-debugging-address=127.0.0.1" in headless_args
    assert not any("remote-allow-origins" in arg for arg in headless_args)
    assert headless_args[-1] == "about:blank"


def test_cookie_filtering_and_netscape_serialization_for_all_platforms():
    for platform in ("ks", "dy", "bili", "youtube"):
        raw = _sample_cdp_cookies(platform)
        filtered = plain_browser.filter_platform_cookies(raw, platform)
        assert plain_browser.has_platform_login_cookie(filtered, platform)
        text = plain_browser.cdp_cookies_to_netscape(filtered, platform)
        normalized = cookies.normalize_platform_netscape(text, platform)
        assert "#HttpOnly_" in normalized

    # YouTube must NOT treat google.com-only cookies as completed YouTube sign-in.
    google_only = [
        {"name": "SAPISID", "value": "only-google", "domain": ".google.com", "path": "/", "secure": True, "httpOnly": False, "expires": int(time.time()) + 3600}
    ]
    filtered_google = plain_browser.filter_platform_cookies(google_only, "youtube")
    assert len(filtered_google) == 1
    assert not plain_browser.has_platform_login_cookie(filtered_google, "youtube")

    # False domain suffix must always be rejected.
    evil = [
        {"name": "sessionid", "value": "stolen", "domain": ".douyin.com.evil.example", "path": "/", "secure": True, "httpOnly": True, "expires": int(time.time()) + 3600}
    ]
    assert plain_browser.filter_platform_cookies(evil, "dy") == []


class _FakeTwoStageBrowser:
    def __init__(self, platform, home, *, captured, open_flag=None, auto_close=False, open_error=None):
        self.platform = platform
        self.home = home
        self.captured = captured
        self.open_flag = open_flag if open_flag is not None else [True]
        self.auto_close = auto_close
        self.open_error = open_error
        self.closed = False
        self.read_called = False

    def open_plain(self, cancelled):
        if cancelled.is_set():
            raise plain_browser.PlainBrowserCancelled("已取消登录。")
        if self.open_error is not None:
            raise self.open_error
        return "Edge"

    def is_plain_open(self):
        if self.auto_close:
            return False
        return bool(self.open_flag[0])

    def read_cookies_after_close(self, cancelled):
        if cancelled.is_set():
            raise plain_browser.PlainBrowserCancelled("已取消登录。")
        self.read_called = True
        return list(self.captured)

    def close(self):
        self.closed = True


@pytest.fixture
def popup_env(setup, monkeypatch):
    config, alice, bob, _, _ = setup
    config = replace(config, comment_crawler_url="http://private-worker", comment_crawler_token="internal")
    monkeypatch.setattr(platform_cookies_api, "settings", config)
    monkeypatch.setattr(local_login, "settings", config)
    signed_alice = TestClient(main.app, base_url="https://localhost:8000", client=("127.0.0.1", 51001), cookies=alice.cookies)
    signed_bob = TestClient(main.app, base_url="https://localhost:8000", client=("127.0.0.1", 51002), cookies=bob.cookies)
    remote_alice = TestClient(main.app, base_url="https://38.76.203.181:8443", client=("198.51.100.9", 51003), cookies=alice.cookies)
    sync_calls = []

    def fake_service(method, path, **kwargs):
        if path == "/health":
            return {"platform_credential_sync": 1, "account_cookies": True}
        sync_calls.append((method, path, kwargs))
        return {"revision": kwargs["json"]["revision"], "status": kwargs["json"]["status"]}

    monkeypatch.setattr(comments_api, "service_request", fake_service)
    monkeypatch.setattr(platform_cookies_api, "verify_platform_cookie", lambda *_: None)
    monkeypatch.setattr(
        platform_cookies_api,
        "local_popup_capabilities",
        lambda req: (
            {"local_available": True, "local_reason": None, "browser_name": "Edge"}
            if req.client and req.client.host == "127.0.0.1"
            else {"local_available": False, "local_reason": "remote", "browser_name": None}
        ),
    )
    return config, signed_alice, signed_bob, remote_alice, sync_calls


def _wait_terminal(client, platform, session_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        res = client.get(f"/cookies/platforms/{platform}/popup/{session_id}")
        assert res.status_code == 200, res.text
        last = res.json()
        if last["status"] in platform_popup_login.TERMINAL_STATUSES:
            return last
        time.sleep(0.03)
    raise AssertionError(f"Popup session did not finish in time: {last}")


@pytest.mark.parametrize("platform", ["ks", "dy", "bili", "youtube"])
def test_local_popup_end_to_end_saves_encrypted_and_syncs_all_platforms(popup_env, monkeypatch, platform):
    config, alice, bob, remote_alice, sync_calls = popup_env
    created = []
    manager = platform_popup_login.PlatformPopupManager(
        browser_factory=lambda p, home: created.append(
            _FakeTwoStageBrowser(p, home, captured=_sample_cdp_cookies(p))
        ) or created[-1],
        poll_interval=0.02,
        startup_grace=0.02,
    )
    monkeypatch.setattr(platform_cookies_api, "popup_login_manager", manager)

    # Capabilities report local availability only for local client.
    local_meta = alice.get("/cookies/platforms").raise_for_status().json()
    assert local_meta["popup_login"]["local_available"] is True
    assert local_meta["popup_login"]["browser_name"] == "Edge"
    remote_meta = remote_alice.get("/cookies/platforms").raise_for_status().json()
    assert remote_meta["popup_login"]["local_available"] is False
    assert remote_alice.post(f"/cookies/platforms/{platform}/popup/start").status_code == 403

    started = alice.post(f"/cookies/platforms/{platform}/popup/start").raise_for_status().json()
    sid = started["session_id"]

    # Cross-account access must be blocked.
    assert bob.get(f"/cookies/platforms/{platform}/popup/{sid}").status_code == 404
    assert bob.post(f"/cookies/platforms/{platform}/popup/{sid}/finish").status_code == 404
    assert bob.delete(f"/cookies/platforms/{platform}/popup/{sid}").status_code == 404

    # Trigger explicit finish.
    alice.post(f"/cookies/platforms/{platform}/popup/{sid}/finish").raise_for_status()
    final = _wait_terminal(alice, platform, sid)
    assert final["status"] == "confirmed" and final["completed"] is True
    assert final["credential"]["status"] == "active"
    assert "synth" not in str(final)
    assert created[-1].read_called and created[-1].closed

    # Encrypted in SQLite, never plaintext; isolated per owner.
    db_bytes = config.db_path.read_bytes()
    assert b"synth" not in db_bytes
    saved = CredentialStore(config.db_path).load("account:" + A, platform)
    assert saved is not None and "#HttpOnly_" in saved["content"]
    assert CredentialStore(config.db_path).load("account:" + B, platform) is None

    if platform in {"ks", "dy", "bili"}:
        assert len(sync_calls) == 1
        assert sync_calls[0][1] == f"/platforms/{platform}/credential"
    else:
        assert sync_calls == []


def test_local_popup_missing_cookie_or_clear_preserves_existing_credential(popup_env, monkeypatch):
    config, alice, _, _, _ = popup_env
    vault = CredentialStore(config.db_path)
    original_text = "# Netscape HTTP Cookie File\n#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tkeep-old\n"
    vault.save("account:" + A, "dy", original_text, verified_at=time.time(), status="active")

    # 1) User closes window without logging in -> fails cleanly without overwriting existing credential.
    manager = platform_popup_login.PlatformPopupManager(
        browser_factory=lambda p, home: _FakeTwoStageBrowser(p, home, captured=[], auto_close=True),
        poll_interval=0.02,
        startup_grace=0.01,
    )
    monkeypatch.setattr(platform_cookies_api, "popup_login_manager", manager)
    started = alice.post("/cookies/platforms/dy/popup/start").raise_for_status().json()
    final = _wait_terminal(alice, "dy", started["session_id"])
    assert final["status"] == "failed"
    assert "未检测到" in final["message"]
    assert vault.load("account:" + A, "dy")["content"] == original_text

    # 2) Clearing platform during an active popup cancels the popup and prevents late save.
    open_flag = [True]
    manager2 = platform_popup_login.PlatformPopupManager(
        browser_factory=lambda p, home: _FakeTwoStageBrowser(p, home, captured=_sample_cdp_cookies(p), open_flag=open_flag),
        poll_interval=0.02,
        startup_grace=0.01,
    )
    monkeypatch.setattr(platform_cookies_api, "popup_login_manager", manager2)
    started2 = alice.post("/cookies/platforms/dy/popup/start").raise_for_status().json()
    assert alice.delete("/cookies/platforms/dy").raise_for_status().json()["status"] == "revoked"
    final2 = _wait_terminal(alice, "dy", started2["session_id"])
    assert final2["status"] == "cancelled"
    assert vault.load("account:" + A, "dy") is None


def test_cloud_helper_v2_supports_all_four_platforms_and_verification(popup_env, monkeypatch):
    config, _, _, remote_alice, sync_calls = popup_env
    anonymous = TestClient(main.app, base_url="https://38.76.203.181:8443")

    start_res = remote_alice.post("/cookies/helper/start", json={"platform": "youtube"})
    assert start_res.status_code == 200, start_res.text
    start_data = start_res.json()
    assert start_data["platform"] == "youtube" and start_data["platform_name"] == "YouTube"
    token = parse_qs(urlsplit(start_data["launch_url"]).query)["token"][0]

    claim_res = anonymous.post("/cookies/helper/claim", headers={"Authorization": "Bearer " + token})
    assert claim_res.status_code == 200, claim_res.text
    claim_data = claim_res.json()
    assert claim_data["platform"] == "youtube" and claim_data["platform_name"] == "YouTube"
    upload_token = claim_data["upload_token"]

    complete_res = anonymous.post(
        "/cookies/helper/complete",
        headers={"Authorization": "Bearer " + upload_token},
        json={"cookies": _sample_cdp_cookies("youtube")},
    )
    assert complete_res.status_code == 200, complete_res.text
    assert complete_res.json()["saved"] is True
    assert "yt-synth-login" not in complete_res.text
    assert CredentialStore(config.db_path).load("account:" + A, "youtube") is not None
    status_data = remote_alice.get(f"/cookies/helper/{start_data['session_id']}/status").raise_for_status().json()
    assert status_data["completed"] is True and status_data["platform"] == "youtube"

    # Verification failure on helper complete marks session failed with safe message and preserves existing credential.
    def reject(*_):
        raise platform_cookies_api.PlatformVerificationError("invalid", "B站未确认登录。请登录后重新导出 Cookies。")

    monkeypatch.setattr(platform_cookies_api, "verify_platform_cookie", reject)
    start_bili = remote_alice.post("/cookies/helper/start", json={"platform": "bili"}).raise_for_status().json()
    bili_token = parse_qs(urlsplit(start_bili["launch_url"]).query)["token"][0]
    bili_upload = anonymous.post("/cookies/helper/claim", headers={"Authorization": "Bearer " + bili_token}).raise_for_status().json()["upload_token"]
    failed_res = anonymous.post(
        "/cookies/helper/complete",
        headers={"Authorization": "Bearer " + bili_upload},
        json={"cookies": _sample_cdp_cookies("bili")},
    )
    assert failed_res.status_code == 422
    bili_status = remote_alice.get(f"/cookies/helper/{start_bili['session_id']}/status").raise_for_status().json()
    assert bili_status["status"] == "failed" and "未确认登录" in bili_status.get("message", "")
    assert CredentialStore(config.db_path).load("account:" + A, "bili") is None


def test_helper_capture_platform_and_save_uses_two_stage_engine(monkeypatch):
    posted = []

    class FakeClient:
        def post(self, action, token, data=None, *, failed=False):
            posted.append((action, token, data, failed))
            if action == "complete":
                return {"saved": True, "username": "alice", "platform": "ks"}
            return {"status": "claimed"}

    cancelled = threading.Event()
    finish_requested = threading.Event()
    updates = []
    opened = []
    browser_holder = []

    def make_browser(platform, home):
        b = _FakeTwoStageBrowser(platform, home, captured=_sample_cdp_cookies(platform))
        browser_holder.append(b)
        return b

    def on_opened(name):
        opened.append(name)
        finish_requested.set()

    result = helper_core.capture_platform_and_save(
        FakeClient(),
        {"platform": "ks", "platform_name": "快手", "upload_token": "u" * 43, "expires_in": 60},
        cancelled,
        finish_requested,
        updates.append,
        on_opened=on_opened,
        browser_factory=make_browser,
        startup_grace=0.01,
        poll_interval=0.02,
    )
    assert result["saved"] is True
    assert opened == ["Edge"]
    assert browser_holder[0].read_called and browser_holder[0].closed
    complete_calls = [call for call in posted if call[0] == "complete"]
    assert len(complete_calls) == 1
    assert any(item["name"] == "kuaishou.server.web_st" for item in complete_calls[0][2]["cookies"])


@pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("POPUP_REAL_BROWSER_TEST") != "1",
    reason="Set POPUP_REAL_BROWSER_TEST=1 on Windows to run real Chromium Stage-2 headless CDP verification.",
)
def test_real_chromium_headless_stage2_decrypts_synthetic_httponly_cookie(tmp_path):
    """Real Chromium smoke test: write a synthetic HttpOnly cookie into a disposable profile,
    close it, then verify Stage-2 PlainBrowserLoginSession.read_cookies_after_close decrypts it."""
    assert plain_browser.browser_launch_issue() is None
    exe, name = plain_browser.find_chromium_browser()
    assert exe and name

    session = plain_browser.PlainBrowserLoginSession("dy", tmp_path)
    root = session.home / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    session.exe = exe
    session.browser_name = name
    session.profile = plain_browser._bounded_mkdtemp(root, prefix="popup-")

    # Seed one synthetic HttpOnly cookie using a short-lived headless browser on the same profile.
    import json
    from itertools import count
    import websocket
    from local_helper.process import OwnedProcess

    proc = OwnedProcess(session.headless_arguments(exe, session.profile))
    port_file = session.profile / "DevToolsActivePort"
    ws = None
    try:
        deadline = time.monotonic() + 20.0
        ws_url = None
        while time.monotonic() < deadline:
            if port_file.is_file():
                lines = port_file.read_text(encoding="utf-8").splitlines()
                ws_url = f"ws://127.0.0.1:{int(lines[0])}{lines[1].strip()}"
                break
            time.sleep(0.15)
        assert ws_url, "Seed headless browser did not publish DevToolsActivePort"
        ws = websocket.create_connection(ws_url, timeout=10, suppress_origin=True, http_no_proxy=["127.0.0.1", "localhost"])
        ids = count(1)
        plain_browser._cdp_call(
            ws,
            ids,
            "Storage.setCookies",
            {
                "cookies": [
                    {
                        "name": "sessionid",
                        "value": "real-chromium-stage2-synthetic",
                        "domain": ".douyin.com",
                        "path": "/",
                        "secure": True,
                        "httpOnly": True,
                        "expires": int(time.time()) + 3600,
                    }
                ]
            },
        )
        plain_browser._cdp_call(ws, ids, "Browser.close", timeout=3.0)
    finally:
        if ws is not None:
            ws.close()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.terminate()
        proc.close()

    # Now run the actual Stage-2 reader on the closed profile.
    cancelled = threading.Event()
    try:
        captured = session.read_cookies_after_close(cancelled)
        filtered = plain_browser.filter_platform_cookies(captured, "dy")
        assert plain_browser.has_platform_login_cookie(filtered, "dy")
        assert any(
            c["name"] == "sessionid" and c["value"] == "real-chromium-stage2-synthetic" and c["httpOnly"]
            for c in filtered
        )
    finally:
        session.close()
    assert not session.profile.exists()
