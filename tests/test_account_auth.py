from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.account_auth as accounts
import app.comments_api as comments
import app.main as main
import app.security as security
import app.workflow as workflow
from app.config import Settings
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo
from app.task_store import SQLiteTaskStore
from conftest import wait_for_task


@pytest.fixture
def client(monkeypatch, tmp_path):
    config = Settings(
        mock_mode=True, auth_token=None, auth_username="ynchen",
        auth_password_hash=accounts.hash_password("test-password"),
        auth_session_secret="test-session-secret",
        tmp_dir=tmp_path / "tmp", media_dir=tmp_path / "media",
        results_dir=tmp_path / "results", db_path=tmp_path / "tasks.db",
    )
    config.ensure_dirs()
    for module in (main, security, accounts, workflow):
        monkeypatch.setattr(module, "settings", config)
    monkeypatch.setattr(main, "task_store", SQLiteTaskStore(config.db_path))
    accounts._attempts.clear()
    return TestClient(main.app)


def sign_in(client):
    return client.post("/auth/login", json={"username": "ynchen", "password": "test-password"})


def test_auth_me_returns_no_account_id_without_an_account(client):
    me = client.get("/auth/me").json()
    assert me["authenticated"] is False
    assert me["account_id"] is None


def test_stale_browser_account_id_is_rejected_before_processing_payload(client):
    sign_in(client)
    response = client.post("/llm/test", content="invalid JSON",
                           headers={"X-VideoInsight-Account-Id": "account:previous"})
    assert response.status_code == 409
    assert response.json()["code"] == "account_changed"
    assert client.get("/tasks", headers={"X-VideoInsight-Account-Id": "admin%3Aynchen"}).status_code == 200


def test_anonymous_page_redirects_and_api_is_protected(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/comments", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/view/example-task", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/queue").status_code == 401
    assert client.get("/comment-api/platforms").status_code == 401
    assert client.get("/login").status_code == 200
    assert client.get("/health").json()["login_required"] is True
    for method, path in [("GET", "/tasks"), ("GET", "/docs"), ("GET", "/openapi.json"), ("POST", "/analyze-file"), ("GET", "/tasks/unknown/media"), ("POST", "/llm/test")]:
        assert client.request(method, path).status_code == 401
    assert client.post("/auth/session", json={"token": "anything"}).status_code == 401


def test_login_and_logout_with_cookie(client):
    response = sign_in(client)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "test-password" not in cookie
    assert client.get("/").status_code == 200
    assert client.get("/tasks").status_code == 200
    me = client.get("/auth/me").json()
    assert me["username"] == "ynchen"
    assert me["account_id"] == "admin:ynchen"
    assert client.get("/login", follow_redirects=False).headers["location"] == "/"
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/tasks").status_code == 401


def test_admin_analysis_is_visible_and_usable_from_a_fresh_browser(client):
    assert sign_in(client).status_code == 200
    first_browser = {"X-Client-Id": "first-browser"}
    response = client.post("/analyze-file", files={"file": ("sample.txt", b"mock media")}, headers=first_browser)
    assert response.status_code == 202
    task_id = response.json()["task_id"]
    assert wait_for_task(client, task_id, headers=first_browser)["status"] == "succeeded"

    second_browser = TestClient(main.app)
    assert sign_in(second_browser).status_code == 200
    second_headers = {"X-Client-Id": "second-browser"}
    summary = second_browser.get("/tasks?view=summary", headers=second_headers).json()
    assert [task["task_id"] for task in summary] == [task_id]
    queue = second_browser.get("/queue", headers=second_headers).json()
    assert [task["task_id"] for task in queue["tasks"]] == [task_id]
    detail = second_browser.get(f"/tasks/{task_id}").json()
    assert detail["result"]["transcript"]
    for task in (summary[0], queue["tasks"][0], detail):
        assert task["request"]["client_id"] is None
    assert second_browser.get(f"/tasks/{task_id}/media").content == b"mock media"
    assert second_browser.post(f"/tasks/{task_id}/used").status_code == 200
    assert second_browser.delete(f"/tasks/{task_id}").status_code == 204
    assert client.get(f"/tasks/{task_id}", headers=first_browser).status_code == 404


def test_admin_recovers_only_the_legacy_history_from_the_original_browser(client):
    legacy = main.task_store.create(AnalyzeRequest(url="https://example.com/legacy", client_id="original-browser"))
    unrelated = main.task_store.create(AnalyzeRequest(url="https://example.com/unrelated", client_id="unrelated-browser"))
    unowned = main.task_store.create(AnalyzeRequest(url="https://example.com/unowned"))
    main.task_store.set_succeeded(legacy.task_id, AnalysisResult(
        mode=AnalysisMode.summary, transcript="legacy transcript", output="legacy report",
        media=MediaInfo(source_url=legacy.request.url),
    ))

    assert sign_in(client).status_code == 200
    for _ in range(2):
        assert client.get("/auth/me", headers={"X-Client-Id": "unrelated-browser"}).status_code == 200
    second_browser = TestClient(main.app)
    assert sign_in(second_browser).status_code == 200
    assert second_browser.get("/tasks").json() == []

    # The original browser still carries the server-issued browser identity cookie.
    client.cookies.set(main.CLIENT_COOKIE_NAME, "original-browser")
    for _ in range(2):
        assert client.get("/auth/me", headers={"X-Client-Id": "original-browser"}).status_code == 200
    assert [task["task_id"] for task in second_browser.get("/tasks").json()] == [legacy.task_id]
    assert second_browser.get(f"/tasks/{legacy.task_id}").json()["result"]["output"] == "legacy report"
    assert second_browser.get(f"/tasks/{unrelated.task_id}").status_code == 404
    assert second_browser.get(f"/tasks/{unowned.task_id}").status_code == 404


def test_admin_link_retry_recovers_its_legacy_task_before_loading_history(client):
    key = uuid4()
    original_id = "original-browser"
    task_id = sha256(f"{key.hex}:{original_id}".encode()).hexdigest()[:32]
    url = "https://example.com/legacy"
    main.task_store.create(AnalyzeRequest(url=url, client_id=original_id), task_id=task_id)
    other = main.task_store.create(AnalyzeRequest(url=url, client_id=original_id))

    assert sign_in(client).status_code == 200
    response = client.post("/analyze", json={"url": url}, headers={
        "X-Client-Id": original_id, "Idempotency-Key": str(key),
    })
    assert response.status_code == 202
    assert response.json()["task_id"] == task_id
    assert client.get(f"/tasks/{task_id}").status_code == 200
    assert client.get(f"/tasks/{other.task_id}").status_code == 404


def test_admin_can_read_and_export_only_comments_linked_to_owned_history(client, monkeypatch):
    job_id = "a" * 32
    task = main.task_store.create(AnalyzeRequest(url="https://example.com/video", client_id="original-browser"))
    main.task_store.set_succeeded(task.task_id, AnalysisResult(
        mode=AnalysisMode.summary, transcript="transcript", output="report",
        diagnostics={"comment_job_id": job_id}, media=MediaInfo(source_url=task.request.url),
    ))
    assert sign_in(client).status_code == 200
    client.cookies.set(main.CLIENT_COOKIE_NAME, "original-browser")
    assert client.get("/auth/me", headers={"X-Client-Id": "original-browser"}).status_code == 200
    alternate = TestClient(main.app, headers={"X-Client-Id": "elsewhere"})
    assert sign_in(alternate).status_code == 200

    calls = []

    def service(method, path, *, params):
        calls.append((method, path, params["owner"]))
        assert params["owner"] == "original-browser"
        return {"id": job_id, "owner": params["owner"], "url": task.request.url}

    monkeypatch.setattr(comments, "service_request", service)
    monkeypatch.setattr(comments, "prepare_account_cookies", lambda *_: None)
    base = f"/comment-api/jobs/{job_id}"
    params = {"task_id": task.task_id}
    for method, path in (("GET", base), ("GET", f"{base}/comments"), ("POST", f"{base}/retry")):
        response = alternate.request(method, path, params=params)
        assert response.status_code == 200
        if not path.endswith("/comments"):
            assert "owner" not in response.json()
    assert len(calls) == 4
    assert alternate.get(f"/comment-api/jobs/{'b' * 32}", params=params).status_code == 404
    assert alternate.get(base, params={"task_id": "unknown"}).status_code == 404
    assert alternate.post(f"{base}/retry", params=params, headers={"Origin": "https://other.example"}).status_code == 403
    assert len(calls) == 4

    real_client = httpx.Client

    def export_response(request):
        assert request.url.params["owner"] == "original-browser"
        return httpx.Response(200, content=b'{"content":"captured comment"}\n')

    monkeypatch.setattr(comments, "settings", replace(main.settings, comment_crawler_url="http://crawler.test", comment_crawler_token="test-token"))
    monkeypatch.setattr(comments.httpx, "Client", lambda **_: real_client(transport=httpx.MockTransport(export_response)))
    assert alternate.get(f"{base}/export", params=params).content == b'{"content":"captured comment"}\n'


@pytest.mark.parametrize("username,password", [("wrong", "test-password"), ("ynchen", "wrong"), ("用户名", "密码")])
def test_wrong_credentials_are_rejected(client, username, password):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 401
    assert accounts.SESSION_COOKIE_NAME not in response.cookies


def test_forged_and_expired_sessions_are_rejected(client, monkeypatch):
    valid = accounts.create_session()
    for value in ["forged", valid[:-1] + ("a" if valid[-1] != "a" else "b"), "1.nonce.%C3%A9"]:
        client.cookies.set(accounts.SESSION_COOKIE_NAME, value)
        assert client.get("/tasks").status_code == 401
    client.cookies.set(accounts.SESSION_COOKIE_NAME, valid)
    real_time = accounts.time.time()
    monkeypatch.setattr(accounts.time, "time", lambda: real_time + accounts.SESSION_MAX_AGE + 1)
    assert client.get("/tasks").status_code == 401


def test_password_change_invalidates_sessions(client, monkeypatch):
    sign_in(client)
    assert client.get("/tasks").status_code == 200
    monkeypatch.setattr(accounts, "settings", replace(accounts.settings, auth_password_hash=accounts.hash_password("new-password")))
    assert client.get("/tasks").status_code == 401


def test_login_rate_limit(client):
    for _ in range(10):
        assert client.post("/auth/login", json={"username": "ynchen", "password": "bad"}).status_code == 401
    response = sign_in(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "300"


def test_cross_origin_login_and_logout_are_rejected(client):
    for path in ["/auth/login", "/auth/logout"]:
        assert client.post(path, json={"username": "ynchen", "password": "test-password"}, headers={"Origin": "https://other.example"}).status_code == 403


def test_password_hash_is_salted_and_verified():
    first, second = accounts.hash_password("same"), accounts.hash_password("same")
    assert first != second
    assert accounts.verify_password("same", first)
    assert not accounts.verify_password("wrong", first)
    assert not accounts.verify_password("same", "invalid")


def test_server_model_metadata_excludes_credentials(client, monkeypatch):
    sign_in(client)
    config = replace(main.settings, llm_provider="deepseek", deepseek_api_key="private-test-key", llm_model="deepseek-flash")
    monkeypatch.setattr(main, "settings", config)
    response = client.get("/config")
    assert response.json()["llm"]["configured"] is True
    assert response.json()["llm"]["model"] == "deepseek-flash"
    assert "private-test-key" not in response.text


def test_default_model_probe_ignores_untrusted_endpoint(client, monkeypatch):
    sign_in(client)
    monkeypatch.setattr(main, "settings", replace(main.settings, llm_provider="deepseek", deepseek_api_key="private-test-key"))
    calls = []

    class Probe:
        def __init__(self, config, **kwargs):
            calls.append(kwargs)

        def probe(self):
            return {"ok": True}

    monkeypatch.setattr(main, "OpenAICompatibleAnalyzer", Probe)
    response = client.post("/llm/test", json={"llm_base_url": "https://attacker.example", "llm_provider": "custom"})
    assert response.json()["ok"] is True
    assert calls == [{}]
