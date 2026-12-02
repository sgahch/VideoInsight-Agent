from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import cookies, main
from app.account_auth import task_account_scope
from app.adapters import downloader
from crawler_service.credentials import CredentialStore
from tests.test_local_login import A, setup


def netscape(domain=".douyin.com", value="synthetic-cookie", expires=0):
    return f"# Netscape HTTP Cookie File\n#HttpOnly_{domain}\tTRUE\t/\tTRUE\t{expires}\tsessionid\t{value}\n"


def test_netscape_preserves_http_only_and_rejects_false_suffixes():
    original = netscape(expires=int(time.time()) + 3600)
    mixed = original + ".douyin.com.invalid\tTRUE\t/\tTRUE\t0\ttoken\tforeign\n"
    assert cookies.normalize_platform_netscape(mixed, "dy") == original
    assert cookies.netscape_cookie_header(original, "https://www.douyin.com/user/self") == "sessionid=synthetic-cookie"
    assert not cookies.netscape_cookie_header(original, "https://www.douyin.com.invalid/")
    with pytest.raises(ValueError):
        cookies.normalize_platform_netscape(netscape(".douyin.com.invalid"), "dy")
    with pytest.raises(ValueError):
        cookies.normalize_platform_netscape(netscape(expires=1), "dy")


def test_netscape_skips_unnamed_browser_cookies_without_dropping_named_rows():
    original = netscape()
    unnamed = ".douyin.com\tTRUE\t/\tTRUE\t0\t\tunnamed-fixture\n"
    mixed = original + unnamed
    assert cookies.normalize_platform_netscape(mixed, "dy") == original
    assert cookies.netscape_cookie_header(mixed, "https://www.douyin.com/user/self") == "sessionid=synthetic-cookie"
    with pytest.raises(ValueError):
        cookies.normalize_platform_netscape(original + unnamed.replace("\t\t", "\tbad name\t"), "dy")


def test_status_lists_only_supported_platforms_and_requires_https(setup):
    _, alice, _, _, _ = setup
    response = alice.get("/cookies/platforms")
    assert response.status_code == 403
    signed = TestClient(main.app, base_url="https://testserver", cookies=alice.cookies)
    response = signed.get("/cookies/platforms")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert [item["platform"] for item in response.json()["platforms"]] == ["ks", "dy", "bili", "youtube"]
    assert all(item["status"] == "missing" for item in response.json()["platforms"])


@pytest.mark.parametrize("base_url, peer, origin, expected", [
    ("http://127.0.0.1:8000", "127.0.0.1", "https://localhost:8444", "https://localhost:8444/#cookies"),
    ("https://localhost:8444", "127.0.0.1", "https://localhost:8444", None),
    ("http://127.0.0.1:8000", "192.0.2.8", "https://localhost:8444", None),
    ("http://example.test", "127.0.0.1", "https://localhost:8444", None),
    ("http://127.0.0.1:8000", "127.0.0.1", "https://unrelated.test", None),
    ("http://127.0.0.1:8000", "127.0.0.1", "http://localhost:8444", None),
])
def test_platform_https_address_is_only_advertised_to_the_local_http_workspace(setup, monkeypatch, base_url, peer, origin, expected):
    config, alice, _, _, _ = setup
    monkeypatch.setattr(main, "settings", replace(config, local_https_origin=origin))
    client = TestClient(main.app, base_url=base_url, client=(peer, 51000), cookies=alice.cookies)
    assert client.get("/config").raise_for_status().json()["platform_cookie_https_url"] == expected


@pytest.fixture
def authorization(setup, monkeypatch):
    from app import comments_api, platform_cookies_api
    config, alice, bob, _, _ = setup
    config = replace(config, comment_crawler_url="http://private-worker", comment_crawler_token="internal")
    monkeypatch.setattr(platform_cookies_api, "settings", config)
    signed = TestClient(main.app, base_url="https://testserver", cookies=alice.cookies)
    other = TestClient(main.app, base_url="https://testserver", cookies=bob.cookies)
    calls = []

    def service(method, path, **kwargs):
        if path == "/health":
            return {"platform_credential_sync": 1, "account_cookies": True}
        calls.append((method, path, kwargs))
        return {"revision": kwargs["json"]["revision"], "status": kwargs["json"]["status"]}

    monkeypatch.setattr(comments_api, "service_request", service)
    return platform_cookies_api, config, signed, other, calls


def test_verifies_before_encrypted_save_and_preserves_valid_credential(authorization, monkeypatch):
    api, config, alice, bob, calls = authorization
    monkeypatch.setattr(api, "verify_platform_cookie", lambda *_: None)
    route = "/cookies/platforms/dy/verify"
    response = alice.post(route, json={"content": netscape()}, headers={"Origin": "https://foreign.invalid"})
    assert response.status_code == 403 and "no-store" in response.headers["cache-control"]
    assert alice.post(route, json={"content": netscape(".youtube.com")}).status_code == 400
    assert alice.post(route, json={"content": netscape(), "owner": "admin:other"}).status_code == 400
    saved = alice.post(route, json={"content": netscape()}).raise_for_status().json()
    assert saved["status"] == "active" and saved["verified_at"] > 0
    assert "content" not in saved and b"synthetic-cookie" not in config.db_path.read_bytes()
    assert calls[0][2]["params"] == {"owner": "account:" + A}
    assert next(row for row in bob.get("/cookies/platforms").json()["platforms"] if row["platform"] == "dy")["status"] == "missing"

    def offline(*_):
        raise api.PlatformVerificationError("network", "抖音验证连接失败。")

    monkeypatch.setattr(api, "verify_platform_cookie", offline)
    response = alice.post(route, json={"content": netscape(value="replacement-secret")})
    assert response.status_code == 503 and "replacement-secret" not in response.text
    assert CredentialStore(config.db_path).load("account:" + A, "dy")["content"] == netscape()
    assert len(calls) == 1


def test_clear_during_platform_verification_prevents_late_save(authorization, monkeypatch):
    api, config, alice, _, _ = authorization
    started, proceed = threading.Event(), threading.Event()

    def slow_verification(*_):
        started.set()
        assert proceed.wait(4)

    monkeypatch.setattr(api, "verify_platform_cookie", slow_verification)
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = pool.submit(alice.post, "/cookies/platforms/dy/verify", json={"content": netscape()})
        try:
            assert started.wait(2)
            assert alice.delete("/cookies/platforms/dy").raise_for_status().json()["status"] == "revoked"
        finally:
            proceed.set()
        assert result.result(timeout=5).status_code == 409
    assert CredentialStore(config.db_path).load("account:" + A, "dy") is None


def test_worker_outage_leaves_retryable_encrypted_save_and_revocation(authorization, monkeypatch):
    from fastapi import HTTPException
    from app import comments_api

    api, config, alice, _, calls = authorization
    monkeypatch.setattr(api, "verify_platform_cookie", lambda *_: None)
    healthy = comments_api.service_request
    monkeypatch.setattr(comments_api, "service_request", lambda *_args, **_kwargs: (_ for _ in ()).throw(HTTPException(503)))
    path = "/cookies/platforms/bili"
    candidate = netscape(".bilibili.com")
    saved = alice.post(path + "/verify", json={"content": candidate}).raise_for_status().json()
    assert saved["status"] == "pending_sync" and saved["sync_pending"]
    vault = CredentialStore(config.db_path)
    version = vault.public("account:" + A, "bili")["revision"]
    monkeypatch.setattr(comments_api, "service_request", healthy)
    assert alice.post(path + "/sync").raise_for_status().json()["status"] == "active"
    assert calls[-1][2]["json"]["revision"] == version

    def unavailable(*_args, **_kwargs):
        raise HTTPException(503)

    monkeypatch.setattr(comments_api, "service_request", unavailable)
    removed = alice.delete(path).raise_for_status().json()
    assert removed["status"] == "revoked" and removed["sync_pending"]
    assert vault.load("account:" + A, "bili") is None
    monkeypatch.setattr(comments_api, "service_request", healthy)
    assert not alice.post(path + "/sync").raise_for_status().json()["sync_pending"]
    sent = calls[-1][2]["json"]
    assert sent["status"] == "revoked" and sent["content"] is None and sent["revision"] != version


def test_yt_dlp_stages_only_the_selected_accounts_platform_and_cleans_up(tmp_path, monkeypatch):
    from app.config import Settings

    config = Settings(db_path=tmp_path / "tasks.db", media_dir=tmp_path / "media", ytdlp_cookies_file=None)
    monkeypatch.setattr(downloader, "settings", config)
    vault = CredentialStore(config.db_path)
    owner = "account:" + A
    vault.save(owner, "youtube", netscape(".youtube.com", "youtube-synthetic"), verified_at=time.time())
    vault.save(owner, "dy", netscape(value="douyin-synthetic"), verified_at=time.time())
    task = tmp_path / "task"
    task.mkdir()
    with task_account_scope(owner):
        with pytest.raises(RuntimeError):
            with downloader._task_cookie_file("https://www.youtube.com/watch?v=abcdefghi01", task) as path:
                assert path.parent == task and "youtube-synthetic" in path.read_text()
                assert "douyin-synthetic" not in path.read_text()
                raise RuntimeError("mock download failed")
        assert not list(task.iterdir())
        vault.revoke(owner, "youtube", managed=True)
        with downloader._task_cookie_file("https://www.youtube.com/watch?v=abcdefghi01", task) as path:
            assert path is None
        legacy = downloader.cookie_storage_path(config)
        legacy.parent.mkdir(parents=True)
        legacy.write_text(netscape(".bilibili.com", "old-bilibili"), encoding="utf-8")
        vault.revoke(owner, "bili")
        with downloader._task_cookie_file("https://www.bilibili.com/video/BV1fZPQzuERu", task) as path:
            assert path is None
        assert legacy.exists()
