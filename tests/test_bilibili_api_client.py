"""Client contract tests against the pinned library when installed; never live HTTP."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from crawler_service import bilibili_client as client_module


@pytest.mark.parametrize("url,expected", [
    ("https://www.bilibili.com/video/BV1nnsS6uEf2/?spm_id_from=fixture", {"bvid": "BV1nnsS6uEf2"}),
    ("https://m.bilibili.com/video/av123/", {"aid": 123}),
    ("https://b23.tv/abc?redirect=http://127.0.0.1", {"short_url": "https://b23.tv/abc"}),
])
def test_video_url_extracts_only_expected_identifier(url, expected):
    assert client_module.video_reference(url) == expected


@pytest.mark.parametrize("url", [
    "https://evil.example/video/BV1nnsS6uEf2", "http://127.0.0.1/video/av1",
    "https://bilibili.com.evil.example/video/av1", "https://bilibili.com@127.0.0.1/video/av1",
    "https://bilibili.com:8080/video/av1", "file:///video/av1",
    "https://www.bilibili.com/bangumi/play/ep123", "https://www.bilibili.com/video/av0",
    "https://b23.tv/../redirect", "https://b23.tv/a\\@127.0.0.1", "https://b23.tv/a\n",
])
def test_unsafe_or_non_video_urls_are_rejected_before_network(url):
    with pytest.raises(ValueError):
        client_module.video_reference(url)


def test_controlled_shortlink_is_resolved_without_requesting_destination_video():
    requests = []
    def respond(request):
        requests.append(str(request.url))
        assert "cookie" not in request.headers
        return httpx.Response(302, headers={"location": "https://www.bilibili.com/video/av123?from=fixture"})
    result = asyncio.run(client_module.resolve_bilibili_url("https://b23.tv/abc", transport=httpx.MockTransport(respond)))
    assert result == {"aid": 123}
    assert requests == ["https://b23.tv/abc"]


@pytest.mark.parametrize("target", ["http://127.0.0.1/private", "https://evil.example/", "http://169.254.169.254/", "https://www.bilibili.com/redirect?url=http://localhost"])
def test_shortlink_external_redirect_never_gets_requested(target):
    requests = []
    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": target})
    with pytest.raises(ValueError):
        asyncio.run(client_module.resolve_bilibili_url("https://b23.tv/abc", transport=httpx.MockTransport(respond)))
    assert requests == ["https://b23.tv/abc"]


def test_shortlink_rejects_private_dns_before_socket(monkeypatch):
    import socket
    from app.url_safety import UnsafeURL
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(UnsafeURL):
        asyncio.run(client_module.resolve_bilibili_url("https://b23.tv/abc"))


def test_shortlink_cancellation_stops_before_a_second_request():
    requests = []
    async def respond(request):
        requests.append(str(request.url))
        await asyncio.sleep(10)
        return httpx.Response(302, headers={"location": "https://b23.tv/next"})
    async def run():
        task = asyncio.create_task(client_module.resolve_bilibili_url("https://b23.tv/abc", transport=httpx.MockTransport(respond)))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert requests == ["https://b23.tv/abc"]
    asyncio.run(run())


@pytest.mark.parametrize("status,kind", [(412, "restricted"), (429, "restricted"), (403, "restricted"), (503, "network")])
def test_guarded_transport_classifies_http_rejection_before_library_parse(status, kind):
    requests = []
    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(status, headers={"Retry-After": "19"})
    async def run():
        transport = client_module.GuardedTransport(interval=0, transport=httpx.MockTransport(respond))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(client_module.BilibiliError) as error:
                await client.get("https://api.bilibili.com/x/reply")
            assert error.value.kind == kind
            if status == 503:
                assert error.value.retry_after == 19
        assert len(requests) == 1
    asyncio.run(run())


def test_real_library_uses_current_credentials_time_order_and_reply_page(monkeypatch):
    lib = pytest.importorskip("bilibili_api", reason="Pinned library is isolated in .venv-comments")
    requests = []
    def respond(request):
        requests.append(request)
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/fedcba9876543210fedcba9876543210.png"}}})
        if "view" in request.url.path:
            return httpx.Response(200, json={"code": 0, "data": {"aid": 123, "title": "fixture"}})
        if request.url.path.endswith("/reply/reply"):
            return httpx.Response(200, json={"code": 0, "data": {"replies": [], "page": {"num": 2, "size": 20, "count": 20}}})
        return httpx.Response(200, json={"code": 0, "data": {"replies": [], "cursor": {"is_end": True}}})
    monkeypatch.setattr(client_module.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    async def run():
        client = client_module.BilibiliClient("SESSDATA=fixture; bili_jct=csrf; DedeUserID=123", interval=0)
        try:
            assert await client.validate() is True
            assert (await client.info("https://www.bilibili.com/video/av123"))["aid"] == 123
            await client.roots(123, "time", "next-offset")
            await client.replies(123, "9007199254740993", 2)
            assert lib.get_session() is client.session
            assert lib.request_settings.get_enable_auto_buvid() is False
            assert lib.request_settings.get_enable_bili_ticket() is False
            assert lib.request_settings.get_wbi_retry_times() == 1
        finally:
            await client.aclose()
    asyncio.run(run())
    root = next(r for r in requests if "pagination_str" in r.url.params)
    assert root.url.params["mode"] == "2"
    assert root.url.params["pagination_str"] == '{"offset":"next-offset"}'
    sub = next(r for r in requests if r.url.path.endswith("/reply/reply"))
    assert sub.url.params["pn"] == "2" and sub.url.params["ps"] == "20"
    assert sub.url.params["root"] == "9007199254740993"
    assert all("SESSDATA=fixture" in r.headers.get("cookie", "") for r in requests)


def test_real_library_restricted_response_has_no_internal_retry(monkeypatch):
    pytest.importorskip("bilibili_api", reason="Pinned library is isolated in .venv-comments")
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(412, text="private details")
    monkeypatch.setattr(client_module.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    async def run():
        client = client_module.BilibiliClient("SESSDATA=fixture", interval=0)
        try:
            with pytest.raises(client_module.BilibiliError) as error:
                await client.roots(123, "time", "")
            assert error.value.kind == "restricted"
        finally:
            await client.aclose()
    asyncio.run(run())
    assert len(requests) == 1
