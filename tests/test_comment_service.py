from __future__ import annotations

import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from crawler_service.store import Store


@pytest.fixture
def service(monkeypatch,tmp_path):
    monkeypatch.setenv("COMMENT_CRAWLER_STATE",str(tmp_path))
    monkeypatch.setenv("COMMENT_CRAWLER_TOKEN","private-service-token")
    module=importlib.import_module("crawler_service.api")
    monkeypatch.setattr(module,"STATE",tmp_path)
    monkeypatch.setattr(module,"store",Store(tmp_path/"comments.db"))
    for name in ('scheduled', 'executing', 'retry_requested', 'interactive_retries', 'verify_retries'):
        monkeypatch.setattr(module, name, set())
    pending=[]
    monkeypatch.setattr(module,"schedule",pending.append)
    client=TestClient(module.app,headers={"Authorization":"Bearer private-service-token"})
    return client,module,pending


def test_internal_token_and_platform_cookie_status_do_not_expose_secrets(service):
    client,module,pending=service
    assert TestClient(module.app).get("/platforms").status_code==401
    assert TestClient(module.app).get("/health").status_code==200
    assert client.put("/platforms/dy/cookies",json={"content":"sessionid=secret-value"}).json()=={"saved":True,"storage":"database"}
    assert "secret-value" not in client.get("/platforms").text
    assert client.get("/platforms").json()[0]["cookies_configured"]
    assert client.delete("/platforms/dy/cookies").status_code==200
    assert not client.get("/platforms").json()[0]["cookies_configured"]


@pytest.mark.parametrize("platform,domain,url", [
    ("ks", "kuaishou.com", "https://www.kuaishou.com/short-video/123"),
    ("dy", "douyin.com", "https://www.douyin.com/video/123"),
    ("bili", "bilibili.com", "https://www.bilibili.com/video/av123"),
])
def test_replica_revocation_blocks_worker_fallback_to_legacy_files(service, platform, domain, url):
    import asyncio

    from crawler_service.cookie_storage import cookie_path
    from crawler_service.credentials import CredentialStore
    from crawler_service.worker import run

    client, module, _ = service
    owner = "account:" + "a" * 32
    other_owner = "account:" + "b" * 32
    path = cookie_path(module.STATE, platform, owner)
    path.parent.mkdir(parents=True)
    path.write_text("legacy=fixture")
    endpoint = f"/platforms/{platform}/credential"
    now = time.time()
    secret = "synthetic-cookie-value"
    text = f"# Netscape HTTP Cookie File\n.{domain}\tTRUE\t/\tTRUE\t0\tsession\t{secret}\n"
    payload = {"content": text, "expires_at": None, "verified_at": now,
               "revision": "active-revision", "updated_at": now, "status": "active"}
    params = {"owner": owner}

    assert TestClient(module.app).put(endpoint, json=payload, params=params).status_code == 401
    assert client.get("/health").json()["platform_credential_sync"] == 1
    response = client.put(endpoint, json=payload, params=params)
    assert response.status_code == 200
    assert response.json()["revision"] == "active-revision"
    assert response.json()["status"] == "active"
    assert secret not in response.text
    assert secret.encode() not in (module.STATE / "comments.db").read_bytes()
    vault = CredentialStore(module.STATE / "comments.db")
    assert vault.load(owner, platform)["content"] == text
    assert vault.load(other_owner, platform) is None
    assert not next(row for row in client.get("/platforms", params={"owner": other_owner}).json()
                    if row["id"] == platform)["cookies_configured"]

    revoked = {**payload, "content": None, "verified_at": None, "status": "revoked",
               "revision": "revoked-revision", "updated_at": now + 1}
    assert client.put(endpoint, json=revoked, params=params).json()["status"] == "revoked"
    assert client.put(endpoint, json=payload, params=params).status_code == 409
    assert client.put(f"/platforms/{platform}/cookies", json={"content": "legacy=new"}, params=params).status_code == 409
    assert client.delete(f"/platforms/{platform}/cookies", params=params).status_code == 409
    assert path.read_text() == "legacy=fixture"
    row = next(row for row in client.get("/platforms", params=params).json() if row["id"] == platform)
    assert row["authorization_status"] == "revoked" and not row["cookies_configured"]

    job = module.store.create(owner, url)
    asyncio.run(run(job["id"]))
    assert module.store.job(job["id"])["status"] == "needs_login"


def test_replica_invalid_payload_does_not_echo_secret(service):
    client, _, _ = service
    secret = "synthetic-invalid-value"
    response = client.put("/platforms/bili/credential", json={
        "content": {"cookie": secret}, "expires_at": None, "verified_at": None,
        "revision": "bad-revision", "updated_at": time.time(), "status": "active",
    })
    assert response.status_code in {400, 422}
    assert secret not in response.text


@pytest.mark.parametrize("authenticated", [True, False])
def test_mediacrawler_stages_scoped_cookies_without_legacy_login(service, monkeypatch, authenticated):
    import asyncio
    import sys
    import types

    from crawler_service import worker

    client, module, _ = service
    config = types.ModuleType("config")
    monkeypatch.setitem(sys.modules, "config", config)
    monkeypatch.setattr(worker, "upstream_dir", lambda: module.STATE)
    monkeypatch.setattr(worker, "runtime_status", lambda: {
        "source_installed": True, "playwright_installed": True, "node_installed": True,
    })
    observed = []
    short_link_headers = []

    class BrowserContext:
        async def add_cookies(self, entries):
            observed.extend(entries)

        async def close(self):
            pass

    class Client:
        def __init__(self):
            self.headers = {"Cookie": "shared=root", "User-Agent": "fixture-browser"}

        async def pong(self):
            return authenticated

        async def resolve_short_url(self, url):
            short_link_headers.append(self.headers.copy())
            return "https://www.kuaishou.com/short-video/123"

    class Crawler:
        async def launch_browser(self, *args):
            return BrowserContext()

        async def start(self):
            self.browser_context = await self.launch_browser(object())
            client = Client()
            if not await client.pong():
                observed.append("legacy login")
            await client.resolve_short_url("https://v.gifshow.com/f/example")
            assert client.headers["Cookie"] == "shared=root"

    core = types.ModuleType("media_platform.kuaishou.core")
    core.KuaishouCrawler = Crawler
    platform_client = types.ModuleType("media_platform.kuaishou.client")
    platform_client.KuaiShouClient = Client
    monkeypatch.setitem(sys.modules, core.__name__, core)
    monkeypatch.setitem(sys.modules, platform_client.__name__, platform_client)
    now = time.time()
    content = ("# Netscape HTTP Cookie File\n"
               ".kuaishou.com\tTRUE\t/\tTRUE\t0\tshared\troot\n"
               "#HttpOnly_www.kuaishou.com\tFALSE\t/private\tTRUE\t0\tprivate\tvalue\n")
    client.put("/platforms/ks/credential", json={
        "content": content, "expires_at": None, "verified_at": now,
        "revision": "verified-revision", "updated_at": now, "status": "active",
    }).raise_for_status()
    job = module.store.create("", "https://www.kuaishou.com/short-video/123")

    asyncio.run(worker.run(job["id"]))

    assert config.COOKIES == "shared=root"
    assert observed == [
        {"name": "shared", "value": "root", "domain": ".kuaishou.com",
         "path": "/", "secure": True, "httpOnly": False},
        {"name": "private", "value": "value", "domain": "www.kuaishou.com",
         "path": "/private", "secure": True, "httpOnly": True},
    ]
    result = module.store.job(job["id"])
    assert result["status"] == "blocked"
    if authenticated:
        assert short_link_headers == [{"User-Agent": "fixture-browser"}]
    else:
        assert not short_link_headers
        assert "平台 Cookies 授权" in result["message"]


@pytest.mark.parametrize("platform,content,expected",[
    ("dy","Cookie: sessionid=secret", "sessionid=secret"),
    ("bili",json.dumps([{"name":"SESSDATA","value":"secret","domain":".bilibili.com"},{"name":"foreign","value":"drop","domain":"evil.com"}]),"SESSDATA=secret"),
    ("xhs","# Netscape HTTP Cookie File\n#HttpOnly_.xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\tsecret\n.evil.com\tTRUE\t/\tFALSE\t0\tforeign\tdrop", "web_session=secret"),
    ("ks",json.dumps({"cookies":[{"name":"kuaishou.server.web_st","value":"secret","domain":"www.kuaishou.com"}]}),"kuaishou.server.web_st=secret"),
])
def test_cookie_import_formats_and_domain_filtering(service,platform,content,expected):
    client,module,pending=service
    assert client.put(f"/platforms/{platform}/cookies",json={"content":content}).status_code==200
    if platform in {"ks", "dy", "bili"}:
        from crawler_service.credentials import CredentialStore
        assert CredentialStore(module.STATE/"comments.db").load("", platform)["content"] == expected
        assert not (module.STATE/"cookies"/f"{platform}.txt").exists()
    else:
        assert (module.STATE/"cookies"/f"{platform}.txt").read_text()==expected


@pytest.mark.parametrize("content",["", "not a cookie", "a=b\r\nInjected: header", "{invalid}","[]"])
def test_invalid_cookies_are_rejected(service,content):
    client,module,pending=service
    assert client.put("/platforms/dy/cookies",json={"content":content}).status_code==400


def test_owner_checks_export_pagination_retry_and_cancellation(service):
    client,module,pending=service
    response=client.post("/jobs",json={"url":"https://v.douyin.com/test/","owner":"a"})
    assert response.status_code==202
    job=response.json();job_id=job["id"]
    assert pending==[job_id]
    assert client.get(f"/jobs/{job_id}",params={"owner":"b"}).status_code==404
    assert client.get(f"/jobs/{job_id}/export",params={"owner":"b"}).status_code==404
    assert client.post(f"/jobs/{job_id}/retry",params={"owner":"b"}).status_code==404
    assert client.post(f"/jobs/{job_id}/cancel",params={"owner":"b"}).status_code==404
    module.store.save(job_id,[{"comment_id":str(i),"content":"<script>评论</script>","root_comment_id":"0" if i else None} for i in range(501)])
    page=client.get(f"/jobs/{job_id}/comments",params={"owner":"a","offset":100,"limit":100}).json()
    assert page["total"]==501 and len(page["items"])==100
    assert page["items"][0]["comment_id"]=="100"
    exported=client.get(f"/jobs/{job_id}/export",params={"owner":"a"})
    assert len(exported.text.splitlines())==501
    assert json.loads(exported.text.splitlines()[-1])["comment_id"]=="500"
    assert client.post(f"/jobs/{job_id}/cancel",params={"owner":"a"}).json()["status"]=="cancelled"
    assert client.post(f"/jobs/{job_id}/retry",params={"owner":"a"}).status_code==202


def test_worker_without_cookies_returns_actionable_status(service,monkeypatch):
    import asyncio
    from crawler_service.worker import run
    client,module,pending=service
    job=module.store.create("a","https://www.bilibili.com/video/BV1test")
    asyncio.run(run(job["id"]))
    assert module.store.job(job["id"])["status"]=="needs_login"


@pytest.mark.parametrize("platform, message, expected", [
    ("win32", "抖音要求人机验证，评论采集已停止。", True),
    ("win32", "抓取未完成（TimeoutError）。请检查登录状态。", True),
    ("win32", "其他原因导致采集失败。", False),
    ("linux", "抖音要求人机验证，评论采集已停止。", False),
])
def test_retry_opens_a_visible_worker_only_for_the_local_windows_challenge(service, monkeypatch, platform, message, expected):
    from types import SimpleNamespace

    _, api, scheduled = service
    job = api.store.create("owner", "https://www.douyin.com/video/123")
    api.store.status(job["id"], "blocked", message)
    monkeypatch.setattr(api, "sys", SimpleNamespace(platform=platform, executable=api.sys.executable))
    monkeypatch.setattr(api.subprocess, "CREATE_NEW_PROCESS_GROUP", 0, raising=False)
    launches = []

    def launch(command, **kwargs):
        launches.append(command)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(api.subprocess, "Popen", launch)
    assert api.retry(job["id"], "owner", interactive=True)["status"] == "queued"
    assert scheduled == [job["id"]]
    api.execute(job["id"])
    assert ("--interactive" in launches[0]) is expected


@pytest.mark.parametrize("peer, crawler_url, expected", [
    ("::1", "http://127.0.0.1:8090", True),
    ("192.0.2.3", "http://127.0.0.1:8090", False),
    ("::1", "https://worker.example.test", False),
])
def test_app_only_suggests_interactive_douyin_retry_to_its_loopback_worker(monkeypatch, peer, crawler_url, expected):
    from dataclasses import replace

    from starlette.requests import Request

    from app import comments_api

    monkeypatch.setattr(comments_api, "settings", replace(comments_api.settings, comment_crawler_url=crawler_url))
    monkeypatch.setattr(comments_api, "prepare_account_cookies", lambda *_: None)

    def service_request(method, path, *, params):
        assert params["owner"] == "browser"
        if method == "GET":
            assert path == "/jobs/" + "1" * 32
            return {"platform": "dy", "url": "https://www.douyin.com/video/123"}
        assert method == "POST" and path == "/jobs/" + "1" * 32 + "/retry"
        return params

    monkeypatch.setattr(comments_api, "service_request", service_request)
    request = Request({"type": "http", "scheme": "https", "path": "/", "client": (peer, 51003),
                       "query_string": b"",
                       "headers": [(b"host", b"localhost:8000"), (b"x-client-id", b"browser")],
                       "server": ("::1", 8000)})
    params = comments_api.action("1" * 32, "retry", request)
    assert params.get("interactive", False) is expected
    assert params["owner"] == "browser"


def test_account_cookie_storage_and_worker_never_fall_back_to_administrator(service):
    import asyncio
    from crawler_service.cookie_storage import cookie_path
    from crawler_service.worker import run

    client, module, _ = service
    a, b = "account:" + "a" * 32, "account:" + "b" * 32
    assert client.get("/health").json()["account_cookies"] is True
    assert client.put("/platforms/dy/cookies", json={"content": "sessionid=admin"}).status_code == 200
    assert not client.get("/platforms", params={"owner": a}).json()[0]["cookies_configured"]
    assert client.put("/platforms/dy/cookies", params={"owner": a},
                      json={"content": "sessionid=alice"}).status_code == 200
    from crawler_service.credentials import CredentialStore
    vault = CredentialStore(module.STATE/"comments.db")
    assert vault.load(a, "dy")["content"] == "sessionid=alice"
    assert not client.get("/platforms", params={"owner": b}).json()[0]["cookies_configured"]
    job = module.store.create(b, "https://www.douyin.com/video/1234567890")
    asyncio.run(run(job["id"]))
    assert module.store.job(job["id"])["status"] == "needs_login"
    client.delete("/platforms/dy/cookies", params={"owner": b}).raise_for_status()
    assert vault.load(a, "dy")["content"] == "sessionid=alice"
    assert vault.load("", "dy")["content"] == "sessionid=admin"


def test_browser_import_is_owned_validated_and_not_scheduled(service):
    from tests.test_browser_capture import complete_capture
    client,module,pending=service
    response=client.post("/jobs/import-browser",json={"owner":"a","snapshot":complete_capture()})
    assert response.status_code==201
    job=response.json()
    assert job["source"]=="local-browser" and job["total"]==3
    assert pending==[]
    assert client.get(f"/jobs/{job['id']}",params={"owner":"b"}).status_code==404
    assert client.post(f"/jobs/{job['id']}/retry",params={"owner":"a"}).status_code==400
    rows=client.get(f"/jobs/{job['id']}/export",params={"owner":"a"}).text.splitlines()
    assert len(rows)==3 and json.loads(rows[1])["pictures"]
    assert client.post("/jobs/import-browser",json={"owner":"a","snapshot":{}}).status_code==400


@pytest.mark.parametrize('platform,url,interactive,expected', [
    ('win32', 'https://www.douyin.com/video/123', True, True),
    ('win32', 'https://www.douyin.com/video/123', False, False),
    ('linux', 'https://www.douyin.com/video/123', True, False),
    ('win32', 'https://www.kuaishou.com/short-video/123', True, False),
])
def test_initial_interactive_grant_is_registered_before_schedule(service, monkeypatch, platform, url, interactive, expected):
    from types import SimpleNamespace
    client, api, _ = service
    monkeypatch.setattr(api, 'sys', SimpleNamespace(platform=platform, executable=api.sys.executable))
    monkeypatch.setattr(api.subprocess, 'CREATE_NEW_PROCESS_GROUP', 0, raising=False)
    launches = []
    monkeypatch.setattr(api.subprocess, 'Popen', lambda command, **kw:
                        launches.append(command) or SimpleNamespace(wait=lambda: 0))
    monkeypatch.setattr(api, 'wait_douyin', lambda *a: 0)
    def immediately_schedule(job_id):
        assert (job_id in api.interactive_retries) is expected
        api.execute(job_id)
    monkeypatch.setattr(api, 'schedule', immediately_schedule)
    response = client.post('/jobs', json={'url': url, 'owner': 'a', 'interactive': interactive})
    assert response.status_code == 202
    assert ('--interactive' in launches[0]) is expected


def test_retry_pending_is_visible_until_old_worker_exits(service):
    client, api, pending = service
    job = api.store.create('a', 'https://www.douyin.com/video/123')
    job_id = job['id']
    api.store.status(job_id, 'blocked', 'verification')
    api.executing.add(job_id)
    response = client.post(f'/jobs/{job_id}/retry', params={'owner': 'a'})
    assert response.json()['retry_pending'] is True
    assert response.json()['status'] == 'blocked'
    assert client.get(f'/jobs/{job_id}', params={'owner': 'a'}).json()['retry_pending'] is True
    assert pending == []
    client.post(f'/jobs/{job_id}/cancel', params={'owner': 'a'}).raise_for_status()
    assert client.get(f'/jobs/{job_id}', params={'owner': 'a'}).json()['retry_pending'] is False


def local_comment_request(peer='127.0.0.1', host='localhost:8000', headers=()):
    from starlette.requests import Request
    return Request({'type': 'http', 'scheme': 'http', 'path': '/', 'query_string': b'',
                    'client': (peer, 51003), 'server': ('127.0.0.1', 8000),
                    'headers': [(b'host', host.encode()), (b'x-client-id', b'browser'), *headers]})


@pytest.mark.parametrize('platform,peer,host,headers,worker,issue,expected', [
    ('win32', '127.0.0.1', 'localhost:8000', [], 'http://127.0.0.1:8090', None, True),
    ('win32', '::1', '[::1]:8000', [], 'http://[::1]:8090', None, True),
    ('linux', '127.0.0.1', 'localhost:8000', [], 'http://localhost:8090', None, False),
    ('win32', '192.0.2.1', 'localhost:8000', [], 'http://localhost:8090', None, False),
    ('win32', '127.0.0.1', 'evil.test', [], 'http://localhost:8090', None, False),
    ('win32', '127.0.0.1', 'localhost:8000', [(b'x-forwarded-for', b'127.0.0.1')], 'http://localhost:8090', None, False),
    ('win32', '127.0.0.1', 'localhost:8000', [(b'x-real-ip', b'127.0.0.1')], 'http://localhost:8090', None, False),
    ('win32', '127.0.0.1', 'localhost:8000', [(b'x-forwarded-for', b'')], 'http://localhost:8090', None, False),
    ('win32', '127.0.0.1', 'localhost:8000', [], 'https://worker.test', None, False),
    ('win32', '127.0.0.1', 'localhost:8000', [], 'http://localhost:8090', 'low integrity', False),
])
def test_auto_interactive_permission_matrix(monkeypatch, platform, peer, host, headers, worker, issue, expected):
    from dataclasses import replace
    from types import SimpleNamespace
    from app import comments_api
    from local_helper import core
    monkeypatch.setattr(comments_api, 'sys', SimpleNamespace(platform=platform), raising=False)
    monkeypatch.setattr(core, 'browser_launch_issue', lambda: issue)
    config = replace(comments_api.settings, comment_crawler_url=worker)
    assert comments_api.can_auto_interactive_douyin(local_comment_request(peer, host, headers), config) is expected


@pytest.mark.parametrize('url,worker,interactive,expected', [
    ('https://www.douyin.com/video/123', 'http://localhost:8090', True, True),
    ('https://www.douyin.com/video/123', 'http://localhost:8090', False, False),
    ('https://www.douyin.com/video/123', 'https://worker.test', True, False),
    ('https://www.kuaishou.com/short-video/123', 'http://localhost:8090', True, False),
])
def test_start_for_analysis_limits_interactive_payload(monkeypatch, url, worker, interactive, expected):
    from dataclasses import replace
    from app import comments_api
    monkeypatch.setattr(comments_api, 'prepare_account_cookies', lambda *a: None)
    sent = []
    monkeypatch.setattr(comments_api, 'service_request', lambda *a, **k: sent.append(k['json']) or {'id': 'job'})
    config = replace(comments_api.settings, comment_crawler_url=worker)
    comments_api.start_for_analysis(url, 'browser', config, interactive=interactive)
    assert sent[0]['url'] == url and sent[0]['owner'] == 'browser'
    assert sent[0].get('interactive', False) is expected


def test_new_comment_job_checks_origin_before_interactive_launch(monkeypatch):
    from fastapi import HTTPException
    from app import comments_api
    calls = []
    monkeypatch.setattr(comments_api, 'can_auto_interactive_douyin', lambda *a: True, raising=False)
    monkeypatch.setattr(comments_api, 'start_for_analysis', lambda *a, **k: calls.append(k) or {'id': 'job'})
    payload = comments_api.NewJob(url='https://www.douyin.com/video/123')
    with pytest.raises(HTTPException) as error:
        comments_api.new_job(payload, local_comment_request(headers=[(b'origin', b'https://evil.test')]))
    assert error.value.status_code == 403 and not calls
    comments_api.new_job(payload, local_comment_request())
    assert calls == [{'interactive': True}]
