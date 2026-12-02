"""Narrow, lazy bilibili-api boundary. No browser or shared account state.

Cookie parsing and API call shapes adapted from ManiaAmaeOvo's MIT scraper;
see crawler_service/licenses/bilibili-scraper-MIT.txt.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from crawler_service.engines import BILIBILI_API_VERSION
from crawler_service.store import platform_for_url


MESSAGES = {
    "login": "B站登录缺失或已失效，请前往“平台 Cookies 授权”完成授权后继续。",
    "restricted": "B站拒绝访问、要求验证或限制请求，已停止；请处理平台限制后手动继续。",
    "limit": "已达到B站接口分页上限，已停止；不会切换排序、账号或引擎。",
    "malformed": "B站返回的数据或分页字段无效，尚未核对完整。",
    "pagination": "B站翻页游标重复或页面没有进展，已停止，尚未核对完整。",
    "count": "回复数量或分页计数不一致，尚未核对完整；评论区可能已变化，原因未确认。",
    "network": "B站临时网络或服务错误，有限重试后仍未完成，请稍后手动继续。",
    "timeout": "本轮采集达到时限，已保留评论及断点，可手动继续。",
    "dependency": "bilibili_api 依赖缺失或版本不兼容，请在独立评论环境安装并运行离线自检。",
    "unexpected": "B站采集发生未预期错误，已停止，已提交的数据保留。",
}


class BilibiliError(Exception):
    def __init__(self, kind: str, *, retry_after: float = 0):
        self.kind, self.retry_after = kind, retry_after
        super().__init__(MESSAGES[kind])


def retry_after_seconds(value: str | None) -> float:
    try:
        return max(0, float(value))
    except (TypeError, ValueError):
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


def classify_error(exc: Exception) -> BilibiliError:
    if isinstance(exc, BilibiliError):
        return exc
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status", None)
    code = getattr(exc, "code", None)
    # Inspect only for classification. Never persist/print exception text or raw data.
    text = str(getattr(exc, "msg", "") or exc).lower()
    if "max offset" in text or "分页上限" in text:
        return BilibiliError("limit")
    if status == 401 or code in {-101, -111}:
        return BilibiliError("login")
    if (
        status in {403, 412, 429} or (isinstance(status, int) and 400 <= status < 500 and status != 408)
        or code in {-102, -352, -403, -412, -509}
        or any(word in text for word in ("captcha", "geetest", "验证码", "风控", "forbidden", "banned"))
        or type(exc).__name__ in {"WbiRetryTimesExceedException", "GeetestException", "ExClimbWuzhiException"}
    ):
        return BilibiliError("restricted")
    if isinstance(exc, (TimeoutError, httpx.TransportError)) or status in {408, 500, 502, 503, 504} or code in {-500, -503}:
        return BilibiliError("network", retry_after=retry_after_seconds(getattr(response, "headers", {}).get("Retry-After")))
    if code is not None:
        return BilibiliError("restricted")
    return BilibiliError("unexpected")


def parse_cookie_str(cookie_str: str) -> dict[str, str | None]:
    values = {}
    for item in cookie_str.split(";"):
        name, separator, value = item.strip().partition("=")
        if separator:
            values[name] = value
    names = {"sessdata": "SESSDATA", "bili_jct": "bili_jct", "dedeuserid": "DedeUserID",
             "buvid3": "buvid3", "buvid4": "buvid4", "ac_time_value": "ac_time_value"}
    return {argument: values.get(name) or None for argument, name in names.items()}


def video_reference(url: str) -> dict:
    """Validate before any request; return only a video identifier or a b23 path."""
    if (not isinstance(url, str) or len(url) > 5000 or "\\" in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ValueError("请填写B站 BV/av 视频链接或 b23.tv 短链接。")
    if platform_for_url(url) != "bili":
        raise ValueError("请填写B站视频链接。")
    parsed = urlsplit(url)
    if parsed.hostname == "b23.tv":
        if not re.fullmatch(r"/[A-Za-z0-9_-]{1,128}/?", parsed.path):
            raise ValueError("B站短链接格式无效。")
        return {"short_url": "https://b23.tv" + parsed.path.rstrip("/")}
    match = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,19})/?", parsed.path)
    if not match:
        raise ValueError("请填写单个B站 BV/av 视频链接。")
    return {"bvid": match[1]} if match[1].startswith("BV") else {"aid": int(match[1][2:])}


class PublicShortTransport(httpx.AsyncBaseTransport):
    """Pin public DNS answers, retaining b23's Host and TLS identity."""
    def __init__(self):
        self.transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request):
        from app.url_safety import resolve_public_url
        destination = await asyncio.to_thread(resolve_public_url, str(request.url), allow_query=True)
        headers = request.headers.copy()
        headers["Host"] = destination.url.netloc.decode("ascii")
        extensions = {**request.extensions, "sni_hostname": destination.url.raw_host.decode("ascii")}
        pinned = httpx.Request(request.method, destination.url.copy_with(host=destination.addresses[0]),
                               headers=headers, stream=request.stream, extensions=extensions)
        return await self.transport.handle_async_request(pinned)

    async def aclose(self):
        await self.transport.aclose()


async def resolve_bilibili_url(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    reference = video_reference(url)
    if "short_url" not in reference:
        return reference
    if transport is None:
        transport = PublicShortTransport()
    current, visited = reference["short_url"], set()
    async with httpx.AsyncClient(transport=transport, timeout=10, trust_env=False, follow_redirects=False) as client:
        for _ in range(5):
            if current in visited:
                raise ValueError("B站短链接跳转循环。")
            visited.add(current)
            if len(visited) > 1:
                await asyncio.sleep(2)
            response = await client.get(current)
            if response.status_code >= 400:
                response.raise_for_status()
            if not response.is_redirect or not response.headers.get("location"):
                raise ValueError("短链接未跳转到B站视频。")
            target = str(response.url.join(response.headers["location"]))
            # Whitelist every hop before requesting it; never request the final video URL.
            reference = video_reference(target)
            if "short_url" not in reference:
                return reference
            current = reference["short_url"]
    raise ValueError("B站短链接跳转次数过多。")


class GuardedTransport(httpx.AsyncBaseTransport):
    """Throttle every actual HTTP request, including library-internal requests."""
    def __init__(self, *, interval: float = 2, transport: httpx.AsyncBaseTransport | None = None):
        self.transport = transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        self.interval, self.last_request, self.requests = interval, 0.0, 0

    async def handle_async_request(self, request):
        if request.url.scheme != "https" or request.url.host != "api.bilibili.com" or request.url.port not in (None, 443):
            raise BilibiliError("restricted")
        await asyncio.sleep(max(0, self.interval - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        self.requests += 1
        response = await self.transport.handle_async_request(request)
        response.request = request
        if response.is_redirect or response.status_code >= 400:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                error = classify_error(exc)
            else:
                error = BilibiliError("restricted")
            await response.aclose()
            raise error
        # Credential.check_valid and the WBI nav helper ignore business codes in this
        # library version. Validate the envelope before either helper sees data.
        await response.aread()
        try:
            envelope = response.json()
            code = envelope.get("code") if isinstance(envelope, dict) else None
            if type(code) is not int:
                raise BilibiliError("malformed")
            if code:
                rejection = Exception()
                rejection.code = code
                rejection.msg = envelope.get("message") or envelope.get("msg") or ""
                raise classify_error(rejection)
        except (ValueError, BilibiliError) as exc:
            await response.aclose()
            raise exc if isinstance(exc, BilibiliError) else BilibiliError("malformed") from None
        return response

    async def aclose(self):
        await self.transport.aclose()


class BilibiliClient:
    def __init__(self, cookies: str, *, interval: float = 2):
        try:
            lib = importlib.import_module("bilibili_api")
            if lib.BILIBILI_API_VERSION != BILIBILI_API_VERSION:
                raise BilibiliError("dependency")
            lib.select_client("httpx")
            lib.request_log.set_on(False)
            lib.request_settings.set_enable_auto_buvid(False)
            lib.request_settings.set_enable_bili_ticket(False)
            # 1 means one attempt, including WBI failures. 0 would disable ALL calls.
            lib.request_settings.set_wbi_retry_times(1)
            lib.request_settings.set_timeout(20)
            lib.request_settings.set_trust_env(False)
            lib.request_settings.set_proxy("")
            lib.request_settings.set_verify_ssl(True)
        except (ImportError, AttributeError) as exc:
            raise BilibiliError("dependency") from None
        for name in ("bilibili-api-request", "httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
        self.lib = lib
        self.credential = lib.Credential(**parse_cookie_str(cookies))
        self.transport = GuardedTransport(interval=interval)
        self.session = httpx.AsyncClient(transport=self.transport, timeout=20, trust_env=False, follow_redirects=False)
        # register_client avoids 17.4.2's set_session requiring a nonempty pool.
        # The injected session keeps redirects, transport and TLS under our control.
        from bilibili_api.clients.HTTPXClient import HTTPXClient
        session = self.session
        class JobHTTPXClient(HTTPXClient):
            def __init__(self, **kwargs):
                super().__init__(session=session)
        lib.register_client("videoinsight_httpx", JobHTTPXClient)
        lib.get_client()

    async def validate(self) -> bool:
        if not self.credential.has_sessdata():
            return False
        result = await self.credential.check_valid()
        if not isinstance(result, bool):
            raise BilibiliError("malformed")
        return result

    async def info(self, url: str) -> dict:
        reference = await resolve_bilibili_url(url)
        return await self.lib.video.Video(**reference, credential=self.credential).get_info()

    async def roots(self, aid: int, order: str, offset: str) -> dict:
        if order != "time":
            raise ValueError("Only time traversal is supported.")
        return await self.lib.comment.get_comments_lazy(
            oid=aid, type_=self.lib.comment.CommentResourceType.VIDEO, offset=offset,
            order=self.lib.comment.OrderType.TIME, credential=self.credential)

    async def replies(self, aid: int, root: str, page: int) -> dict:
        thread = self.lib.comment.Comment(oid=aid, rpid=int(root),
                                         type_=self.lib.comment.CommentResourceType.VIDEO, credential=self.credential)
        return await thread.get_sub_comments(page_index=page, page_size=20)

    async def aclose(self):
        await self.session.aclose()
        self.lib.unregister_client("videoinsight_httpx")
