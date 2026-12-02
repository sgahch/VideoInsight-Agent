from __future__ import annotations

import asyncio
from threading import Event
from urllib.parse import urlsplit

import httpx
import pytest

from app import platform_cookie_verification as verifier


@pytest.fixture
def intercept_probe(monkeypatch):
    real_client = httpx.AsyncClient

    def install(handler):
        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            return real_client(**kwargs, transport=httpx.MockTransport(handler))

        monkeypatch.setattr(httpx, "AsyncClient", client)

    return install


def candidate(url):
    domain = urlsplit(url).hostname.split(".", 1)[1]
    return f"# Netscape HTTP Cookie File\n#HttpOnly_.{domain}\tTRUE\t/\tTRUE\t0\ttest\tsynthetic\n"


@pytest.mark.parametrize(("platform", "method", "url", "payload"), [
    ("bili", "GET", "https://api.bilibili.com/x/web-interface/nav", {"code": 0, "data": {"isLogin": True}}),
    ("dy", "GET", "https://www.douyin.com/aweme/v1/web/user/profile/self/", {"status_code": 0, "user": {"uid": "1234567"}}),
    ("ks", "POST", "https://www.kuaishou.com/graphql", {"data": {"visionProfileUserList": {"result": 1}}}),
    (
        "youtube", "GET", "https://www.youtube.com/feed/subscriptions",
        '<script nonce="test">(function ytBootstrapConfig() {window.ytplayer={};\n'
        'ytcfg.set({"LOGGED_IN":true});})();</script>',
    ),
])
def test_accepts_only_current_account_confirmation(intercept_probe, platform, method, url, payload):
    def respond(request):
        assert str(request.url.copy_with(query=None)) == url
        assert request.method == method
        assert request.headers["Cookie"] == "test=synthetic"
        if platform == "ks":
            assert b"query visionProfileUserList" in request.content
            assert b"mutation" not in request.content
        if isinstance(payload, dict):
            return httpx.Response(200, json=payload)
        return httpx.Response(200, text=payload, headers={"Content-Type": "text/html"})

    intercept_probe(respond)
    assert verifier.verify_platform_cookie(platform, candidate(url)) is None


@pytest.mark.parametrize(("platform", "domain", "payload", "kind"), [
    ("bili", "bilibili.com", {"code": -101, "data": {"isLogin": False}}, "invalid"),
    ("bili", "bilibili.com", {"code": 0, "data": {"isLogin": False}}, "invalid"),
    ("bili", "bilibili.com", {"code": -352}, "blocked"),
    ("bili", "bilibili.com", {"code": 0, "data": {"isLogin": 1}}, "unavailable"),
    ("dy", "douyin.com", {"status_code": 8}, "invalid"),
    ("dy", "douyin.com", {"status_code": 0, "user": {"uid": "0"}}, "unavailable"),
    ("dy", "douyin.com", {"status_code": 0, "user": {"uid": "guest"}}, "unavailable"),
    ("dy", "douyin.com", {"status_code": 20, "status_msg": "请先完成人机验证"}, "blocked"),
    ("ks", "kuaishou.com", {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}], "data": {"visionProfileUserList": None}}, "invalid"),
    ("ks", "kuaishou.com", {"errors": [{"extensions": {"code": "FORBIDDEN"}}], "data": {"visionProfileUserList": {"result": 1}}}, "blocked"),
    ("ks", "kuaishou.com", {"data": {"visionProfile": {"result": 1}}}, "unavailable"),
    ("youtube", "youtube.com", '<script>ytcfg.set({"LOGGED_IN":false});</script>', "invalid"),
    ("youtube", "youtube.com", '<script>ytcfg.set({"LOGGED_IN":"true"});</script>', "unavailable"),
    ("youtube", "youtube.com", '<p>ytcfg.set({"LOGGED_IN":true});</p>', "unavailable"),
    ("youtube", "youtube.com", '<script type="application/json">ytcfg.set({"LOGGED_IN":true});</script>', "unavailable"),
    ("youtube", "youtube.com", '<template><script>ytcfg.set({"LOGGED_IN":true});</script></template>', "unavailable"),
    ("youtube", "youtube.com", '<script>ytcfg.set({"LOGGED_IN":false});</script><script>ytcfg.set({"LOGGED_IN":true});</script>', "unavailable"),
])
def test_rejects_guests_and_unconfirmed_responses(intercept_probe, platform, domain, payload, kind):
    if isinstance(payload, dict):
        response = httpx.Response(200, json=payload)
    else:
        response = httpx.Response(200, text=payload, headers={"Content-Type": "text/html"})
    intercept_probe(lambda _: response)

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie(platform, candidate(f"https://www.{domain}"))

    assert failure.value.kind == kind


def test_cookie_header_preserves_domain_path_and_expiration(intercept_probe):
    source = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/x/web-interface\tTRUE\t0\tsession\tsynthetic\n"
        "api.bilibili.com\tFALSE\t/\tTRUE\t0\tapi\tyes\n"
        "www.bilibili.com\tFALSE\t/\tTRUE\t0\tother_host\tno\n"
        "bilibili.com\tFALSE\t/\tTRUE\t0\thost_only\tno\n"
        ".bilibili.com\tTRUE\t/other\tTRUE\t0\tother_path\tno\n"
        ".bilibili.com\tTRUE\t/\tTRUE\t1\texpired\tno\n"
        ".douyin.com\tTRUE\t/\tTRUE\t0\tother_platform\tno\n"
    )

    def respond(request):
        assert set(request.headers["Cookie"].split("; ")) == {"session=synthetic", "api=yes"}
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True}})

    intercept_probe(respond)
    verifier.verify_platform_cookie("bili", source)


def test_redirect_is_not_followed_and_details_are_not_exposed(intercept_probe):
    def respond(request):
        assert request.url.host == "www.youtube.com"
        return httpx.Response(302, headers={"Location": "https://other.invalid/cookie-value"})

    intercept_probe(respond)

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie("youtube", candidate("https://www.youtube.com"))

    assert failure.value.kind == "blocked"
    assert "cookie-value" not in str(failure.value)


def test_transport_failure_is_sanitized_and_distinct_from_expired_cookie(intercept_probe):
    def respond(request):
        raise httpx.ConnectError("sensitive-raw-error", request=request)

    intercept_probe(respond)

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie("bili", candidate("https://api.bilibili.com"))

    assert failure.value.kind == "network"
    assert "sensitive-raw-error" not in str(failure.value)


def test_total_deadline_applies_to_probe_without_socket_timeouts(intercept_probe, monkeypatch):
    async def respond(_):
        await asyncio.sleep(60)

    intercept_probe(respond)
    monkeypatch.setattr(verifier, "_REQUEST_DEADLINE", 0.01)

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie("dy", candidate("https://www.douyin.com"))

    assert failure.value.kind == "network"


def test_deadline_does_not_wait_for_blocking_dns_cleanup(intercept_probe, monkeypatch):
    resolver_started, allow_resolver_to_finish, resolver_timed_out = Event(), Event(), Event()

    def resolver():
        resolver_started.set()
        if not allow_resolver_to_finish.wait(1):
            resolver_timed_out.set()

    async def respond(_):
        await asyncio.to_thread(resolver)

    intercept_probe(respond)
    monkeypatch.setattr(verifier, "_REQUEST_DEADLINE", 0.2)

    try:
        with pytest.raises(verifier.PlatformVerificationError) as failure:
            verifier.verify_platform_cookie("dy", candidate("https://www.douyin.com"))
        assert failure.value.kind == "network"
        assert resolver_started.is_set()
        assert not resolver_timed_out.is_set()
    finally:
        allow_resolver_to_finish.set()


def test_oversized_response_cannot_confirm_login(intercept_probe):
    body = b'{"code":0,"data":{"isLogin":true}}' + b" " * (1024 * 1024)
    intercept_probe(lambda _: httpx.Response(200, content=body, headers={"Content-Type": "application/json"}))

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie("bili", candidate("https://api.bilibili.com"))

    assert failure.value.kind == "unavailable"


@pytest.mark.parametrize(("status", "kind"), [(401, "invalid"), (403, "blocked"), (429, "blocked"), (503, "network")])
def test_non_success_http_responses_cannot_confirm_login(intercept_probe, status, kind):
    intercept_probe(lambda _: httpx.Response(status, json={"code": 0, "data": {"isLogin": True}}))

    with pytest.raises(verifier.PlatformVerificationError) as failure:
        verifier.verify_platform_cookie("bili", candidate("https://api.bilibili.com"))

    assert failure.value.kind == kind
