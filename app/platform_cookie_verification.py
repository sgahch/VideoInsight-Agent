from __future__ import annotations

import asyncio
import json
import re
from contextlib import aclosing
from html.parser import HTMLParser

import httpx

from app.cookies import netscape_cookie_header


_REQUEST_DEADLINE = 10.0
_JSON_LIMIT = 128 * 1024
_YOUTUBE_LIMIT = 4 * 1024 * 1024
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)
_NAMES = {"bili": "B站", "dy": "抖音", "ks": "快手", "youtube": "YouTube"}
_MESSAGES = {
    "invalid": "{name}未确认登录。请登录后重新导出 Cookies。",
    "network": "连接{name}时发生网络错误。请稍后重试。",
    "blocked": "{name}限制了本次登录验证。请稍后重试。",
    "unavailable": "暂时无法判断{name}登录状态。请稍后重试。",
}
_CHALLENGE = re.compile(r"验证码|安全验证|人机验证|风控|captcha|verify you are human|too many requests", re.I)
_TITLE = re.compile(rb"<title\b[^>]*>([^<]{0,256})</title\s*>", re.I)
_YT_CONFIG = re.compile(
    r"\s*(?:\(function\s+ytBootstrapConfig\s*\(\s*\)\s*\{\s*window\.ytplayer\s*=\s*\{\}\s*;\s*)?"
    r"ytcfg\.set\s*\(\s*(?=\{)"
)
_YT_CONFIG_END = re.compile(r"\s*\)\s*;")


class PlatformVerificationError(Exception):
    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


def _error(platform: str, kind: str) -> PlatformVerificationError:
    return PlatformVerificationError(kind, _MESSAGES[kind].format(name=_NAMES.get(platform, "该平台")))


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _challenge_message(value) -> bool:
    return isinstance(value, str) and bool(_CHALLENGE.search(value))


async def _probe_body(platform, netscape, method, url, *, html=False, **options) -> bytes:
    try:
        cookie = netscape_cookie_header(netscape, url)
    except ValueError:
        raise _error(platform, "invalid") from None
    if not cookie:
        raise _error(platform, "invalid")

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "text/html" if html else "application/json",
        "Accept-Encoding": "identity",
        "Cookie": cookie,
        **options.pop("headers", {}),
    }
    size_limit = _YOUTUBE_LIMIT if html else _JSON_LIMIT
    timeout = httpx.Timeout(6.0, connect=4.0)
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        async with client.stream(method, url, headers=headers, **options) as response:
            status = response.status_code
            if status == 401:
                raise _error(platform, "invalid")
            if 300 <= status < 400 or status in (403, 412, 429, 451):
                raise _error(platform, "blocked")
            if status == 408 or 500 <= status < 600:
                raise _error(platform, "network")
            if status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise _error(platform, "unavailable")
            body = bytearray()
            async with aclosing(response.aiter_bytes()) as chunks:
                async for chunk in chunks:
                    if len(body) + len(chunk) > size_limit:
                        raise _error(platform, "unavailable")
                    body.extend(chunk)
            title = _TITLE.search(body[:8192])
            if title and _challenge_message(title[1].decode("utf-8", errors="replace")):
                raise _error(platform, "blocked")
            if html and response.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "text/html":
                raise _error(platform, "unavailable")
            return bytes(body)


def _json_object(platform: str, body: bytes) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise _error(platform, "unavailable") from None
    if not isinstance(data, dict):
        raise _error(platform, "unavailable")
    return data


async def _verify_bilibili(netscape: str) -> None:
    # Use the same nav check as Credential.check_valid in crawler_service/bilibili_client.py.
    body = await _probe_body(
        "bili", netscape, "GET", "https://api.bilibili.com/x/web-interface/nav",
        headers={"Referer": "https://www.bilibili.com/"},
    )
    data = _json_object("bili", body)
    code, logged_in = data.get("code"), _object(data.get("data")).get("isLogin")
    if type(code) is int:
        if code == 0 and logged_in is True:
            return
        if code == -101 or (code == 0 and logged_in is False):
            raise _error("bili", "invalid")
        if code in (-352, -403, -412, -509):
            raise _error("bili", "blocked")
        if code in (-500, -503):
            raise _error("bili", "network")
    raise _error("bili", "unavailable")


async def _verify_douyin(netscape: str) -> None:
    # OpenBiliClaw's current-account probe confirms status 8 for a guest and 0 + uid for a session.
    body = await _probe_body(
        "dy", netscape, "GET", "https://www.douyin.com/aweme/v1/web/user/profile/self/",
        params={"aid": "6383", "device_platform": "webapp", "channel": "channel_pc_web"},
        headers={"Referer": "https://www.douyin.com/"},
    )
    data = _json_object("dy", body)
    status = data.get("status_code")
    if _challenge_message(data.get("status_msg")):
        raise _error("dy", "blocked")
    if type(status) is int:
        if status == 8:
            raise _error("dy", "invalid")
        if status == 0:
            uid = _object(data.get("user")).get("uid")
            if type(uid) is int and uid > 0:
                return
            if isinstance(uid, str) and uid.isascii() and uid.isdecimal() and uid.strip("0"):
                return
    raise _error("dy", "unavailable")


async def _verify_kuaishou(netscape: str) -> None:
    # MediaCrawler's login ping queries the current account's follow list. Request only the result code.
    body = await _probe_body(
        "ks", netscape, "POST", "https://www.kuaishou.com/graphql",
        json={
            "operationName": "visionProfileUserList",
            "variables": {"ftype": 1},
            "query": "query visionProfileUserList($ftype: Int) { visionProfileUserList(ftype: $ftype) { result } }",
        },
        headers={"Origin": "https://www.kuaishou.com", "Referer": "https://www.kuaishou.com/"},
    )
    data = _json_object("ks", body)
    errors = data.get("errors", [])
    if not isinstance(errors, list):
        raise _error("ks", "unavailable")
    codes = [_object(_object(error).get("extensions")).get("code") for error in errors]
    if any(code in ("FORBIDDEN", "RATE_LIMITED", "TOO_MANY_REQUESTS") for code in codes):
        raise _error("ks", "blocked")
    if "UNAUTHENTICATED" in codes:
        raise _error("ks", "invalid")
    result = _object(_object(data.get("data")).get("visionProfileUserList")).get("result")
    if errors or type(result) is not int or result != 1:
        raise _error("ks", "unavailable")


class _YouTubeBootstrap(HTMLParser):
    def __init__(self):
        super().__init__()
        self._inactive_depth = 0
        self._inline_script = False
        self.login_flags: set[bool] = set()

    def handle_starttag(self, tag, attrs):
        if tag in ("template", "noscript"):
            self._inactive_depth += 1
        elif tag == "script" and not self._inactive_depth:
            attributes = dict(attrs)
            self._inline_script = "src" not in attributes and (attributes.get("type") or "").lower() in (
                "", "text/javascript", "application/javascript",
            )

    def handle_endtag(self, tag):
        if tag in ("template", "noscript") and self._inactive_depth:
            self._inactive_depth -= 1
        elif tag == "script":
            self._inline_script = False

    def handle_data(self, data):
        match = _YT_CONFIG.match(data) if self._inline_script else None
        if not match:
            return
        try:
            config, end = json.JSONDecoder().raw_decode(data, match.end())
        except (ValueError, RecursionError):
            return
        flag = _object(config).get("LOGGED_IN")
        if isinstance(flag, bool) and _YT_CONFIG_END.match(data, end):
            self.login_flags.add(flag)


async def _verify_youtube(netscape: str) -> None:
    # yt-dlp uses this server-rendered bootstrap flag for signed-in YouTube requests.
    body = await _probe_body("youtube", netscape, "GET", "https://www.youtube.com/feed/subscriptions", html=True)
    parser = _YouTubeBootstrap()
    try:
        parser.feed(body.decode("utf-8"))
        parser.close()
    except (AssertionError, UnicodeError):
        raise _error("youtube", "unavailable") from None
    if parser.login_flags == {True}:
        return
    if parser.login_flags == {False}:
        raise _error("youtube", "invalid")
    raise _error("youtube", "unavailable")


_VERIFIERS = {"bili": _verify_bilibili, "dy": _verify_douyin, "ks": _verify_kuaishou, "youtube": _verify_youtube}


def verify_platform_cookie(platform: str, netscape: str) -> None:
    """Check normalized cookies against the platform from a synchronous worker."""
    verifier = _VERIFIERS.get(platform)
    if verifier is None:
        raise _error(platform, "unavailable")

    async def verify():
        async with asyncio.timeout(_REQUEST_DEADLINE):
            await verifier(netscape)

    # A canceled OS DNS lookup can outlive the request. Closing the one-shot loop
    # avoids waiting for its executor after the verification deadline.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(verify())
    except (httpx.RequestError, TimeoutError):
        raise _error(platform, "network") from None
    finally:
        loop.close()
