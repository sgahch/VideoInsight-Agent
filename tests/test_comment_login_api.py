import json
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

import app.account_auth as accounts
import app.adapters.downloader as downloader
import app.comments_api as proxy
import app.comment_login as login
import app.comment_login_api as api
import app.main as main
from app.comment_login import LoginManager
from crawler_service.credentials import CredentialStore
from tests.test_comment_login import Browser, wait
from tests.test_local_login import setup, private_path, A, B


@pytest.fixture
def context(setup, monkeypatch):
    monkeypatch.setattr(api, "browser_launch_issue", lambda: None)
    config, alice, bob, admin, anonymous = setup
    for module in (api, proxy):
        monkeypatch.setattr(module, "settings", config)
    manager = LoginManager(browser_factory=Browser, interval=.001)
    monkeypatch.setattr(api, "login_manager", manager)
    import app.comment_login as manager_module
    monkeypatch.setattr(manager_module, "login_manager", manager)
    calls = []
    def upstream(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"account_cookies": True, "credential_database": True} if path == "/health" else {"saved": True}
    monkeypatch.setattr(proxy, "service_request", upstream)
    local = []
    for original in (alice, bob, admin):
        client = TestClient(main.app, base_url="http://127.0.0.1:8003", client=("127.0.0.1", 12345))
        client.cookies.update(original.cookies)
        local.append(client)
    return config, *local, anonymous, manager, calls


def test_local_scan_is_bound_to_signed_account_and_never_returns_cookie(context):
    config, alice, bob, admin, _, manager, calls = context
    response = alice.post("/comment-api/login/douyin/start", headers={"X-Client-Id": "account:"+B})
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    sid = response.json()["session_id"]
    wait(manager, sid, "account:"+A, {"confirmed"})
    assert alice.get(f"/comment-api/login/douyin/{sid}/status").json()["completed"]
    assert bob.get(f"/comment-api/login/douyin/{sid}/status").status_code == 404
    assert admin.delete(f"/comment-api/login/douyin/{sid}").status_code == 404
    assert CredentialStore(config.db_path).load("account:"+A, "dy")
    assert not CredentialStore(config.db_path).public("account:"+B, "dy")["stored"]
    assert alice.get("/cookies/status").json()["has_login_cookie"]
    assert not bob.get("/cookies/status").json()["exists"]
    assert "synthetic" not in alice.get("/cookies/status").text
    sync = [c for c in calls if c[0] == "PUT"][-1]
    assert sync[2]["params"] == {"owner": "account:"+A}
    assert "synthetic" not in alice.get("/comment-api/login/douyin").text


@pytest.mark.parametrize("from_platform", [False, True])
def test_remote_login_view_is_account_bound_and_resumes_original_job(context, monkeypatch, from_platform):
    import threading

    config, alice, bob, _, _, manager, _ = context
    config = replace(config, cookie_login_mode="remote", cookie_qr_browser_url="http://browser.internal:9222",
                     comment_crawler_url="http://comments.internal", comment_crawler_token="test-token")
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(api, "settings", config)
    completed = threading.Event()
    commands = []
    job_id = "1" * 32
    calls = []

    class Remote:
        def __init__(self, _): pass
        def open(self): pass
        def close(self): pass
        def state(self): return {"verification": not completed.is_set(), "authenticated": completed.is_set()}
        def cookies(self): return Browser().cookies() if completed.is_set() else []
        def login_frame(self): return {"image": "test-frame", "frame": "a" * 32}
        def login_input(self, action):
            commands.append(action.kind)
            completed.set()

    def upstream(method, path, **kwargs):
        calls.append((method, path, kwargs.get("params")))
        if path == "/health":
            return {"account_cookies": True, "credential_database": True}
        if path == f"/jobs/{job_id}":
            return {"platform": "dy", "status": "needs_login", "url": "https://www.douyin.com/video/7694210856855798757"}
        return {"saved": True}

    monkeypatch.setattr(login, "BrowserConnection", Remote)
    monkeypatch.setattr(proxy, "service_request", upstream)
    monkeypatch.setattr(proxy, "canonical_media_url", lambda url, **kwargs: url)
    signed = TestClient(main.app, base_url="https://testserver")
    other = TestClient(main.app, base_url="https://testserver")
    signed.cookies.update(alice.cookies)
    other.cookies.update(bob.cookies)
    root = "/comment-api/login/douyin"
    start_path = "/cookies/qr/start" if from_platform else f"{root}/start?comment_job_id={job_id}"
    sid = signed.post(start_path).raise_for_status().json()["session_id"]
    try:
        wait(manager, sid, "account:" + A, {"verifying"})
        platform = signed.get("/cookies/status").raise_for_status().json()["login_session"]
        assert platform["session_id"] == sid and platform["browser_view_available"]
        assert other.get("/cookies/status").raise_for_status().json()["login_session"] is None
        if from_platform:
            attach = f"{root}/start?comment_job_id={job_id}&existing_session_id={sid}"
            assert signed.post(attach).raise_for_status().json()["session_id"] == sid
        assert signed.post(f"{root}/sync").status_code == 409
        view = f"{root}/{sid}/view"
        assert other.get(view).status_code == 404
        assert signed.get(view).raise_for_status().json()["image"] == "test-frame"
        action = {"kind": "text", "frame": "a" * 32, "text": "123456"}
        assert signed.post(view, json=action, headers={"Origin": "https://outside.invalid"}).status_code == 403
        invalid = signed.post(view, json={**action, "kind": "navigate"})
        assert invalid.status_code == 422 and "123456" not in invalid.text
        assert not CredentialStore(config.db_path).public("account:" + A, "dy")["stored"]
        signed.post(view, json=action).raise_for_status()
        result = wait(manager, sid, "account:" + A, {"confirmed"})
        assert result["resumed_comment_job_id"] == job_id
        assert commands == ["text"]
        assert calls.index(("PUT", "/platforms/dy/cookies", {"owner": "account:" + A})) < calls.index(
            ("POST", f"/jobs/{job_id}/retry", {"owner": "account:" + A}))
        assert signed.get(view).status_code == 409
    finally:
        signed.delete(f"{root}/{sid}")


def test_platform_authorization_reuses_comment_session_and_refreshes_download_cookies(context, monkeypatch):
    config, alice, bob, _, _, manager, calls = context
    config = replace(config, comment_crawler_url="http://comments.internal", comment_crawler_token="test-token")
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(api, "settings", config)
    path = private_path(config, A)
    path.parent.mkdir(parents=True)
    path.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tkeep-me\n", encoding="utf-8")

    assert alice.get("/cookies/status").json()["authorization"]["shared_douyin_login"]
    started = alice.post("/cookies/qr/start", headers={"Origin": "http://127.0.0.1:8003"})
    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    wait(manager, session_id, "account:" + A, {"confirmed"})
    assert alice.get(f"/cookies/qr/{session_id}/status").json()["completed"]
    assert alice.get(f"/comment-api/login/douyin/{session_id}/status").json()["completed"]
    assert bob.get(f"/cookies/qr/{session_id}/status").status_code == 404
    assert not bob.get("/cookies/status").json()["exists"]
    assert config.ytdlp_cookies_file.read_text() == "admin-cookie-preserved"
    assert "keep-me" in path.read_text() and "sessionid" not in path.read_text()
    assert alice.get("/cookies/status").json()["has_login_cookie"]
    monkeypatch.setattr(downloader, "settings", config)
    with accounts.task_account_scope("account:" + A):
        header = downloader.DouyinShareDownloader(config.tmp_dir)._douyin_cookie_header()
    assert header == "sessionid=synthetic=private"
    assert any(method == "PUT" and url == "/platforms/dy/cookies" and extra["params"] == {"owner": "account:" + A}
               for method, url, extra in calls)


def test_platform_scan_saves_download_cookie_while_comment_service_is_outdated(context, monkeypatch):
    config, alice, _, _, _, manager, _ = context
    config = replace(config, comment_crawler_url="http://comments.internal", comment_crawler_token="test-token")
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(api, "settings", config)

    def upstream(method, path, **kwargs):
        assert (method, path) == ("GET", "/health")
        return {"account_cookies": False}
    monkeypatch.setattr(proxy, "service_request", upstream)

    response = alice.post("/cookies/qr/start")
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    wait(manager, session_id, "account:" + A, {"sync_failed"})
    assert alice.get("/cookies/status").json()["has_login_cookie"]
    assert CredentialStore(config.db_path).public("account:" + A, "dy")["status"] == "pending_sync"
    assert alice.post("/comment-api/login/douyin/sync").status_code == 503


def test_video_uses_a_newer_manual_import_until_the_next_scan(context, monkeypatch):
    config, alice, _, _, _, _, _ = context
    monkeypatch.setattr(downloader, "settings", config)
    vault = CredentialStore(config.db_path)
    owner = "account:" + A
    old = vault.save(owner, "dy", "sessionid=original-scan", status="pending_sync")
    response = alice.post("/cookies", files={"file": ("cookies.txt", b"sessionid=new-manual; ttwid=manual")})
    assert response.status_code == 200, response.text
    vault.set_status(owner, "dy", "active", old["revision"])
    client = downloader.DouyinShareDownloader(config.tmp_dir)

    with accounts.task_account_scope(owner):
        assert client._douyin_cookie_header() == "sessionid=new-manual; ttwid=manual"
        vault.save(owner, "dy", "sessionid=scan-without-ttwid")
        assert client._douyin_cookie_header() == "sessionid=new-manual; ttwid=manual"
        vault.save(owner, "dy", "sessionid=new-scan; ttwid=scan")
        assert client._douyin_cookie_header() == "sessionid=new-scan; ttwid=scan"


def test_download_keeps_valid_iesdouyin_ttwid_when_a_new_scan_lacks_it(context, monkeypatch):
    config, alice, _, _, _, _, _ = context
    monkeypatch.setattr(downloader, "settings", config)
    owner = "account:" + A
    imported = b"# Netscape HTTP Cookie File\n.iesdouyin.com\tTRUE\t/\tFALSE\t0\tttwid\told-share\n"
    alice.post("/cookies", files={"file": ("cookies.txt", imported)}).raise_for_status()
    CredentialStore(config.db_path).save(owner, "dy", "sessionid=new-scan-without-ttwid")
    with accounts.task_account_scope(owner):
        assert downloader.DouyinShareDownloader(config.tmp_dir)._douyin_cookie_header() == "ttwid=old-share"


def test_existing_encrypted_comment_authorization_is_available_in_platform_settings(context):
    config, alice, bob, _, _, _, _ = context
    owner = "account:" + A
    vault = CredentialStore(config.db_path)
    vault.save(owner, "dy", "sessionid=existing; ttwid=existing")
    legacy = vault._cipher().encrypt(json.dumps({
        "owner": owner, "platform": "dy", "content": "sessionid=existing; ttwid=existing",
    }).encode())
    with vault.connect() as db:
        db.execute("UPDATE platform_credentials SET encrypted=? WHERE owner=? AND platform='dy'", (legacy, owner))

    assert alice.get("/cookies/status").json()["has_login_cookie"]
    assert not private_path(config, A).exists()
    assert not bob.get("/cookies/status").json()["has_login_cookie"]


def test_online_platform_authorization_uses_signed_admin_without_a_client_id(context, monkeypatch):
    config, _, _, admin, _, manager, calls = context
    endpoint = "http://127.0.0.1:19222"
    config = replace(config, comment_crawler_url="http://comments.internal", comment_crawler_token="test-token",
                     cookie_login_mode="remote", cookie_qr_browser_url=endpoint)
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(api, "settings", config)
    config.ytdlp_cookies_file.unlink()

    class AuthorizedBrowser(Browser):
        def __init__(self, url):
            assert url == endpoint

        def open(self):
            pass

        def state(self):
            return {}

    monkeypatch.setattr(login, "BrowserConnection", AuthorizedBrowser)
    https = TestClient(main.app, base_url="https://testserver", client=("203.0.113.10", 12345))
    https.cookies.update(admin.cookies)
    info = https.get("/cookies/status").json()["authorization"]
    assert info["shared_douyin_login"] and info["mode"] == "remote"

    assert https.post("/cookies/qr/start", headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
    response = https.post("/cookies/qr/start", headers={"Origin": "https://testserver"})
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    wait(manager, session_id, "admin:helper-admin", {"confirmed"})
    assert https.get(f"/cookies/qr/{session_id}/status").json()["completed"]
    assert https.get("/cookies/status").json()["has_login_cookie"]
    assert not config.ytdlp_cookies_file.exists()
    assert CredentialStore(config.db_path).public("admin:helper-admin", "dy")["status"] == "active"
    sync = [extra for method, path, extra in calls if (method, path) == ("PUT", "/platforms/dy/cookies")]
    assert len(sync) == 1 and sync[0]["params"] == {}


def test_remote_and_cross_origin_cannot_open_local_browser(context):
    _, alice, _, _, remote, manager, _ = context
    remote.cookies.update(alice.cookies)
    assert remote.post("/comment-api/login/douyin/start").status_code == 403
    assert alice.post("/comment-api/login/douyin/start", headers={"Origin": "https://evil.invalid"}).status_code == 403
    assert not manager.sessions


def test_public_https_comment_qr_saves_and_syncs_only_the_signed_account(context, monkeypatch):
    config, alice, bob, _, http, manager, calls = context
    endpoint = "http://127.0.0.1:19222"
    monkeypatch.setattr(api, "settings", replace(config, cookie_login_mode="remote", cookie_qr_browser_url=endpoint))
    image = "data:image/png;base64,iVBORw0KGgo="
    browser = Browser()
    authenticated = False

    class CommentQR:
        def __init__(self, url):
            assert url == endpoint

        def open(self):
            pass

        def cookies(self):
            return browser.cookies() if authenticated else []

        def state(self):
            return {"image": image}

        def close(self):
            browser.close()

    monkeypatch.setattr(login, "BrowserConnection", CommentQR)
    manager.browser_factory = None
    https, other = [TestClient(main.app, base_url="https://testserver", client=("203.0.113.10", 12345))
                    for _ in range(2)]
    for client, original in ((https, alice), (other, bob), (http, alice)):
        client.cookies.update(original.cookies)

    root = "/comment-api/login/douyin"
    assert https.get(root).json()["available"] is True
    assert http.post(f"{root}/start").status_code == 403
    assert https.post(f"{root}/start", headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
    started = https.post(f"{root}/start", headers={"Origin": "https://testserver"})
    assert started.status_code == 200, started.text
    sid = started.json()["session_id"]
    path = f"{root}/{sid}/status"
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            public = https.get(path).json()
            if public.get("qr_image_url"):
                break
        assert public["qr_image_url"] == image
        assert "qr_image_url" not in http.get(path).json()
        assert other.get(path).status_code == 404
        authenticated = True
        wait(manager, sid, "account:"+A, {"confirmed"})
        assert https.get(path).json()["completed"] is True
        assert "synthetic" not in https.get(root).text
        assert browser.closed
        assert CredentialStore(config.db_path).public("account:"+A, "dy")["status"] == "active"
        assert not CredentialStore(config.db_path).public("account:"+B, "dy")["stored"]
        sync = [call for call in calls if call[:2] == ("PUT", "/platforms/dy/cookies")]
        assert len(sync) == 1 and sync[0][2]["params"] == {"owner": "account:"+A}
    finally:
        https.delete(f"{root}/{sid}")


def test_qr_is_exposed_only_to_the_local_session_owner(context):
    _, alice, bob, _, remote, manager, _ = context
    image = "data:image/png;base64,iVBORw0KGgo="

    class WaitingBrowser(Browser):
        def cookies(self):
            return []

        def qr_image(self):
            return image

    manager.browser_factory = WaitingBrowser
    remote.cookies.update(alice.cookies)
    sid = alice.post("/comment-api/login/douyin/start").json()["session_id"]
    path = f"/comment-api/login/douyin/{sid}/status"
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            response = alice.get(path)
            if response.json().get("qr_image_url"):
                break
        assert response.json().get("qr_image_url") == image
        assert "no-store" in response.headers["cache-control"]
        assert bob.get(path).status_code == 404
        assert "qr_image_url" not in remote.get(path).json()
        assert "qr_image_url" not in remote.get("/comment-api/login/douyin").json()["session"]
    finally:
        alice.delete(f"/comment-api/login/douyin/{sid}")


def test_old_service_prevents_launch(context, monkeypatch):
    _, alice, _, _, _, manager, _ = context
    monkeypatch.setattr(proxy, "service_request", lambda *a, **k: {"account_cookies": True})
    assert alice.post("/comment-api/login/douyin/start").status_code == 503
    assert not manager.sessions


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
def test_restricted_server_reports_remedy_and_never_opens_a_window(context, monkeypatch, platform):
    _, alice, _, _, _, manager, calls = context
    issue = "请从普通 PowerShell 启动本机服务，无需管理员权限。"
    monkeypatch.setattr(api, "browser_launch_issue", lambda: issue)
    data = alice.get(f"/comment-api/login/{platform}").json()
    assert data["available"] is False and data["message"] == issue
    response = alice.post(f"/comment-api/login/{platform}/start")
    assert response.status_code == 503 and response.json()["detail"] == issue
    assert not manager.sessions


def test_clear_revokes_both_databases_and_legacy_file_cannot_restore(context):
    config, alice, _, _, _, manager, calls = context
    sid = alice.post("/comment-api/login/douyin/start").json()["session_id"]
    wait(manager, sid, "account:"+A, {"confirmed"})
    assert alice.delete("/comment-api/platforms/dy/cookies").status_code == 200
    assert CredentialStore(config.db_path).public("account:"+A, "dy")["status"] == "revoked"
    from tests.test_local_login import private_path
    path = private_path(config, A)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\told-value\n")
    before = len([c for c in calls if c[0] == "PUT"])
    with accounts.task_account_scope("account:"+A):
        proxy.prepare_account_cookies(config)
    assert len([c for c in calls if c[0] == "PUT"]) == before


def test_logout_cancels_pending_window(context):
    _, alice, _, _, _, manager, _ = context
    class Empty(Browser):
        def cookies(self): return []
    manager.browser_factory = Empty
    sid = alice.post("/comment-api/login/douyin/start").json()["session_id"]
    assert alice.post("/auth/logout").status_code == 200
    assert wait(manager, sid, "account:"+A, {"cancelled"})["status"] == "cancelled"


def test_main_clear_also_revokes_database_credential(context):
    config, alice, _, _, _, manager, _ = context
    sid = alice.post("/comment-api/login/douyin/start").json()["session_id"]
    wait(manager, sid, "account:"+A, {"confirmed"})
    assert alice.delete("/cookies").status_code == 200
    assert CredentialStore(config.db_path).public("account:"+A, "dy")["status"] == "revoked"


def test_switching_website_account_cancels_old_scan(context):
    _, alice, _, _, _, manager, _ = context
    class Empty(Browser):
        def cookies(self): return []
    manager.browser_factory = Empty
    sid = alice.post("/comment-api/login/douyin/start").json()["session_id"]
    response = alice.post("/auth/login", json={"username": "b@example.invalid", "password": "helper-user-password"})
    assert response.status_code == 200
    assert manager.status(sid, "account:"+A)["status"] == "cancelled"


def test_clear_sync_failure_blocks_old_service_authorization_on_next_job(context, monkeypatch):
    config, alice, _, _, _, _, _ = context
    CredentialStore(config.db_path).revoke("account:"+A, "dy")
    from fastapi import HTTPException
    def unavailable(method, path, **kwargs):
        if path == "/health": return {"account_cookies": True}
        raise HTTPException(503, "Service unavailable")
    monkeypatch.setattr(proxy, "service_request", unavailable)
    with accounts.task_account_scope("account:"+A), pytest.raises(HTTPException):
        proxy.prepare_account_cookies(config)


def test_manual_import_replaces_pending_scan_in_main_db(context):
    config, alice, _, _, _, manager, _ = context
    vault = CredentialStore(config.db_path)
    vault.save("account:"+A, "dy", "sessionid=old-pending", status="pending_sync")
    response = alice.put("/comment-api/platforms/dy/cookies", json={"content": "sessionid=manual-new"})
    assert response.status_code == 200
    assert vault.load("account:"+A, "dy")["content"] == "sessionid=manual-new"
    assert vault.public("account:"+A, "dy")["status"] == "active"


def test_bilibili_scan_is_account_bound_and_saves_only_to_comment_service(context, monkeypatch):
    import app.comment_login as manager_module
    monkeypatch.setattr(manager_module, "bilibili_cookie_valid", lambda content: True)
    class BiliBrowser(Browser):
        def cookies(self):
            return [{"name": "SESSDATA", "value": "synthetic=private", "domain": ".bilibili.com", "expires": time.time()+60}]
    config, alice, bob, admin, _, manager, calls = context
    manager.browser_factory = BiliBrowser
    response = alice.post("/comment-api/login/bilibili/start", headers={"X-Client-Id": "account:"+B})
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    sid = response.json()["session_id"]
    wait(manager, sid, "account:"+A, {"confirmed"})
    assert alice.get(f"/comment-api/login/bilibili/{sid}/status").json()["completed"]
    assert bob.get(f"/comment-api/login/bilibili/{sid}/status").status_code == 404
    assert admin.delete(f"/comment-api/login/bilibili/{sid}").status_code == 404
    puts = [c for c in calls if c[0] == "PUT" and c[1] == "/platforms/bili/cookies"]
    assert puts, "B站登录态应直接写入评论服务"
    assert puts[-1][2]["json"]["content"] == "SESSDATA=synthetic=private"
    assert puts[-1][2]["json"]["expires_at"] is None
    assert puts[-1][2]["params"] == {"owner": "account:"+A}


def test_bilibili_start_response_names_bilibili_window(context):
    _, alice, _, _, _, manager, _ = context
    response = alice.post("/comment-api/login/bilibili/start", headers={"X-Client-Id": "account:"+B})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["message"] == "正在打开B站登录窗口…"
    assert alice.delete(f"/comment-api/login/bilibili/{payload['session_id']}").status_code == 200


def test_bilibili_remote_and_cross_origin_cannot_open_local_browser(context, monkeypatch):
    import app.comment_login as manager_module
    monkeypatch.setattr(manager_module, "bilibili_cookie_valid", lambda content: True)
    _, alice, _, _, remote, manager, _ = context
    remote.cookies.update(alice.cookies)
    assert remote.post("/comment-api/login/bilibili/start").status_code == 403
    assert alice.post("/comment-api/login/bilibili/start", headers={"Origin": "https://evil.invalid"}).status_code == 403
    assert not manager.sessions
