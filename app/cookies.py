from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from http.cookiejar import Cookie, MozillaCookieJar
from pathlib import Path
from time import time
from urllib.parse import urlsplit


DEFAULT_COOKIE_DOMAIN = ".douyin.com"
IMPORTANT_DOUYIN_COOKIES = {
    "sessionid",
    "sid_guard",
    "sid_tt",
    "passport_csrf_token",
    "odin_tt",
    "ttwid",
    "msToken",
    "s_v_web_id",
}
LOGIN_COOKIE_NAMES = {"sessionid", "sid_guard", "sid_tt"}

PLATFORM_COOKIE_DOMAINS = {
    "ks": ("kuaishou.com",),
    "dy": ("douyin.com", "iesdouyin.com"),
    "bili": ("bilibili.com",),
    "youtube": ("youtube.com", "google.com"),
}
PLATFORM_SESSION_COOKIES = {
    "ks": {"kuaishou.server.web_st", "kuaishou.server.web_ph"},
    "dy": LOGIN_COOKIE_NAMES,
    "bili": {"SESSDATA"},
    "youtube": {"SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID", "LOGIN_INFO"},
}
NETSCAPE_HEADER = "# Netscape HTTP Cookie File"
HTTP_ONLY = "#HttpOnly_"
COOKIE_DOMAIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+\Z")
COOKIE_NAME = re.compile(r"[!#$%&'*+.^_|~0-9A-Za-z\-\x60]+\Z")


class ExpiredPlatformCookies(ValueError):
    pass


@dataclass(frozen=True)
class _NetscapeCookie:
    domain: str
    subdomains: bool
    path: str
    secure: bool
    expires: int
    name: str
    value: str
    http_only: bool

    def line(self) -> str:
        return "\t".join((HTTP_ONLY + self.domain if self.http_only else self.domain,
                          "TRUE" if self.subdomains else "FALSE", self.path,
                          "TRUE" if self.secure else "FALSE", str(self.expires), self.name, self.value))


def platform_cookie_host(host: str, platform: str) -> bool:
    name = host.lower().removeprefix(".")
    # Existing Xiaohongshu downloads may still have a legacy cookie file.
    domains = ("xiaohongshu.com",) if platform == "xhs" else PLATFORM_COOKIE_DOMAINS.get(platform, ())
    return any(name == domain or name.endswith("." + domain)
               for domain in domains)


def cookie_platform_for_media(url: str) -> str | None:
    from app.media_urls import media_platform
    return {"kuaishou": "ks", "douyin": "dy", "bilibili": "bili", "youtube": "youtube",
            "xiaohongshu": "xhs"}.get(media_platform(url))


def _netscape_rows(text: str) -> list[_NetscapeCookie]:
    rows = []
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.removesuffix("\r")
        http_only = line.startswith(HTTP_ONLY)
        if not line.strip() or (line.startswith("#") and not http_only):
            continue
        fields = line.removeprefix(HTTP_ONLY).split("\t")
        if len(fields) != 7:
            raise ValueError("请粘贴 Cookie-Editor 导出的 Netscape 文本。")
        domain, subdomains, path, secure, expires, name, value = fields
        if (not COOKIE_DOMAIN.fullmatch(domain.removeprefix(".")) or len(domain) > 254
                or subdomains not in {"TRUE", "FALSE"} or domain.startswith(".") != (subdomains == "TRUE")
                or secure not in {"TRUE", "FALSE"} or not path.startswith("/")
                or not expires.isascii() or not expires.isdigit() or len(expires) > 12
                or (name and not COOKIE_NAME.fullmatch(name)) or ";" in value
                or any(ord(ch) < 32 or ord(ch) > 126 for ch in path + value)):
            raise ValueError("Netscape Cookie 格式无效，请重新导出。")
        # Some browser exports contain an unnamed row. Never forward it as a Cookie pair.
        if not name:
            continue
        rows.append(_NetscapeCookie(domain.lower(), subdomains == "TRUE", path, secure == "TRUE",
                                    int(expires), name, value, http_only))
    return rows


def normalize_platform_netscape(text: str, platform: str) -> str:
    rows = _netscape_rows(text)
    if not rows:
        raise ValueError("请粘贴 Cookie-Editor 导出的 Netscape 文本。")
    matches = [row for row in rows if platform_cookie_host(row.domain, platform)]
    if not matches:
        raise ValueError("Cookie 不属于所选平台，请从对应的官方网站重新导出。")
    now = time()
    current = [row for row in matches if row.expires == 0 or row.expires > now]
    if not current:
        raise ExpiredPlatformCookies("导出内容中的该平台 Cookie 已过期，请重新登录并导出。")
    return "\n".join([NETSCAPE_HEADER, *(row.line() for row in current)]) + "\n"


def platform_cookie_expiry(text: str, platform: str) -> int | None:
    return min((row.expires for row in _netscape_rows(text)
                if row.name in PLATFORM_SESSION_COOKIES[platform] and row.expires > 0), default=None)


def netscape_cookie_objects(text: str) -> list[dict]:
    now = time()
    return [
        {"domain": row.domain, "path": row.path, "secure": row.secure, "httpOnly": row.http_only,
         "name": row.name, "value": row.value, **({"expires": row.expires} if row.expires else {})}
        for row in _netscape_rows(text) if row.expires == 0 or row.expires > now
    ]


def netscape_cookie_header(text: str, url: str) -> str:
    request = urlsplit(url)
    host, path = request.hostname or "", request.path or "/"
    now = time()
    matched = [
        row for row in _netscape_rows(text)
        if (host == row.domain.lstrip(".") or (row.subdomains and host.endswith(row.domain)))
        and (path == row.path or path.startswith(row.path.removesuffix("/") + "/"))
        and (not row.secure or request.scheme == "https")
        and (row.expires == 0 or row.expires > now)
    ]
    matched.sort(key=lambda row: len(row.path), reverse=True)
    return "; ".join(f"{row.name}={row.value}" for row in matched)


def normalize_cookie_upload(raw: bytes, domain: str = DEFAULT_COOKIE_DOMAIN) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return "# Netscape HTTP Cookie File\n"
    if _looks_like_cookie_json(text):
        return cookie_json_to_netscape(text, domain)
    if _looks_like_netscape(text):
        return text if text.endswith("\n") else text + "\n"
    return header_cookie_to_netscape(text, domain)


def header_cookie_to_netscape(cookie_text: str, domain: str = DEFAULT_COOKIE_DOMAIN) -> str:
    cookie_text = cookie_text.strip()
    if cookie_text.lower().startswith("cookie:"):
        cookie_text = cookie_text.split(":", 1)[1].strip()

    expires = int(time()) + 180 * 24 * 60 * 60
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by VideoInsight Agent from a Cookie header.",
    ]
    for item in cookie_text.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        if not name:
            continue
        lines.append(f"{domain}\tTRUE\t/\tFALSE\t{expires}\t{name}\t{value.strip()}")
    return "\n".join(lines) + "\n"


def cookie_json_to_netscape(cookie_text: str, domain: str = DEFAULT_COOKIE_DOMAIN) -> str:
    payload = json.loads(cookie_text)
    cookies = payload.get("cookies") if isinstance(payload, dict) else payload

    if isinstance(cookies, dict):
        cookies = [{"name": name, "value": value, "domain": domain} for name, value in cookies.items()]
    if not isinstance(cookies, list):
        raise ValueError("Cookie JSON must be a list, a name/value object, or an object with a cookies list.")

    return cookie_objects_to_netscape(cookies, source="Cookie Editor JSON", fallback_domain=domain)


def cookie_dict_to_netscape(cookies: dict[str, str], domain: str = DEFAULT_COOKIE_DOMAIN) -> str:
    cookie_objects = [{"name": name, "value": value, "domain": domain} for name, value in cookies.items()]
    return cookie_objects_to_netscape(cookie_objects, source="QR login session", fallback_domain=domain)


def cookie_objects_to_netscape(
    cookies: list[dict],
    source: str,
    fallback_domain: str = DEFAULT_COOKIE_DOMAIN,
) -> str:
    expires_default = int(time()) + 180 * 24 * 60 * 60
    lines = [
        "# Netscape HTTP Cookie File",
        f"# Generated by VideoInsight Agent from {source}.",
    ]
    for cookie in cookies:
        name = str(cookie.get("name") or "").strip()
        value = str(cookie.get("value") or "")
        if not name:
            continue

        cookie_domain = str(cookie.get("domain") or fallback_domain).strip() or fallback_domain
        if "douyin.com" not in cookie_domain and "bytedance.com" not in cookie_domain:
            continue
        if not cookie_domain.startswith(".") and cookie_domain.endswith("douyin.com"):
            cookie_domain = "." + cookie_domain.removeprefix("www.")

        path = str(cookie.get("path") or "/")
        secure = "TRUE" if cookie.get("secure") else "FALSE"
        expires = _cookie_expires(cookie, expires_default)
        include_subdomains = "TRUE" if cookie_domain.startswith(".") else "FALSE"
        lines.append(f"{cookie_domain}\t{include_subdomains}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def summarize_cookie_text(text: str, *, include_share_domains: bool = False) -> dict[str, object]:
    rows = [
        line.removeprefix("#HttpOnly_").split("\t")
        for line in text.splitlines()
        if line.strip() and (not line.startswith("#") or line.startswith("#HttpOnly_")) and "\t" in line
    ]
    names = set()
    now = time()
    accepts_domain = is_douyin_share_domain if include_share_domains else is_douyin_domain
    for row in rows:
        if len(row) < 7 or not accepts_domain(row[0]) or not row[6]:
            continue
        try:
            expires = int(row[4] or "0")
        except ValueError:
            continue
        if expires == 0 or expires > now:
            names.add(row[5])
    present = sorted(name for name in IMPORTANT_DOUYIN_COOKIES if name in names)
    missing = sorted(name for name in IMPORTANT_DOUYIN_COOKIES if name not in names)
    return {
        "count": len([row for row in rows if len(row) >= 7]),
        "has_login_cookie": bool(names & LOGIN_COOKIE_NAMES),
        "present_important": present,
        "missing_important": missing,
    }


def summarize_cookie_file(path: Path, *, include_share_domains: bool = False) -> dict[str, object]:
    if not path.exists():
        return {
            "exists": False,
            "count": 0,
            "has_login_cookie": False,
            "present_important": [],
            "missing_important": sorted(IMPORTANT_DOUYIN_COOKIES),
        }
    summary = summarize_cookie_text(path.read_text(encoding="utf-8", errors="replace"),
                                    include_share_domains=include_share_domains)
    return {
        "exists": True,
        "path": str(path),
        "size": path.stat().st_size,
        **summary,
    }


def _looks_like_netscape(text: str) -> bool:
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    return any("\t" in line and len(line.split("\t")) >= 7 for line in lines)


def _looks_like_cookie_json(text: str) -> bool:
    return text.startswith("[") or text.startswith("{")


def _cookie_expires(cookie: dict, default: int) -> int:
    value = cookie.get("expires")
    if value in (None, "", -1):
        value = cookie.get("expirationDate")
    try:
        expires = int(float(value))
    except (TypeError, ValueError):
        expires = default
    return expires if expires > 0 else default


def write_normalized_cookie_file(target: Path, raw: bytes, domain: str = DEFAULT_COOKIE_DOMAIN) -> Path:
    text = normalize_cookie_upload(raw, domain)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".import-cookies-", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, target)
        cookie_logout_path(target).unlink(missing_ok=True)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return target


def cookie_logout_path(target: Path) -> Path:
    return target.with_name(target.name + ".signed-out")


def clear_douyin_login_cookies(target: Path) -> int:
    jar = MozillaCookieJar()
    if target.is_file() and target.stat().st_size:
        jar.load(str(target), ignore_discard=True, ignore_expires=True)
    removed = 0
    for cookie in list(jar):
        if is_douyin_domain(cookie.domain):
            jar.clear(cookie.domain, cookie.path, cookie.name)
            removed += 1
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cookie_logout_path(target).touch(mode=0o600)
    if removed and len(jar):
        _save_cookie_jar(jar, target)
    elif not len(jar):
        target.unlink(missing_ok=True)
    return removed


def save_douyin_login_cookies(target: Path, cookies: list[dict]) -> None:
    jar = MozillaCookieJar()
    if target.is_file() and target.stat().st_size:
        jar.load(str(target), ignore_discard=True, ignore_expires=True)
    for cookie in list(jar):
        if is_douyin_domain(cookie.domain):
            jar.clear(cookie.domain, cookie.path, cookie.name)
    for item in cookies:
        domain = str(item.get("domain") or "")
        if not is_douyin_domain(domain):
            continue
        expires = float(item.get("expires", -1))
        jar.set_cookie(Cookie(
            version=0, name=item["name"], value=item["value"], port=None,
            port_specified=False, domain=domain, domain_specified=domain.startswith("."),
            domain_initial_dot=domain.startswith("."), path=item.get("path") or "/",
            path_specified=True, secure=bool(item.get("secure")),
            expires=int(expires) if expires > 0 else None, discard=expires <= 0,
            comment=None, comment_url=None,
            rest={"HTTPOnly": ""} if item.get("httpOnly") else {}, rfc2109=False,
        ))
    _save_cookie_jar(jar, target)
    cookie_logout_path(target).unlink(missing_ok=True)


def _save_cookie_jar(jar: MozillaCookieJar, target: Path) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".qr-cookies-", dir=target.parent)
    os.close(descriptor)
    try:
        jar.save(name, ignore_discard=True, ignore_expires=True)
        with open(name, "r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def is_douyin_domain(domain: str) -> bool:
    domain = domain.lstrip(".").lower()
    return domain == "douyin.com" or domain.endswith(".douyin.com")


def is_douyin_share_domain(domain: str) -> bool:
    host = domain.lstrip(".").lower()
    return is_douyin_domain(host) or host == "iesdouyin.com" or host.endswith(".iesdouyin.com")
