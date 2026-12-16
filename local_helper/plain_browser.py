"""Two-stage plain-browser + headless-CDP cookie capture engine.

Adapted from link-downloader's plain-launch + headless-CDP cookie reading design:
1. Stage 1 launches a genuine, unflagged Edge/Chrome/Brave window with a fresh
   disposable ``--user-data-dir`` (NO ``--remote-debugging-port``, NO
   ``--incognito``, NO page JS injection). Sites like Google/YouTube, Douyin,
   Kuaishou, and Bilibili see an ordinary desktop browser instead of an automated
   session.
2. When the user closes the browser window (or clicks "finish"), Stage 1 sends a
   graceful close signal (``taskkill /PID`` without ``/F``) so Chromium flushes
   its SQLite Cookie database cleanly to disk.
3. Stage 2 briefly launches the exact same browser executable with
   ``--headless=new --remote-debugging-port=0 --remote-debugging-address=127.0.0.1
   about:blank`` against the same disposable profile, calls CDP
   ``Storage.getCookies`` so Chromium itself decrypts App-Bound-Encrypted / DPAPI
   cookies (including HttpOnly/Secure), closes immediately, and removes the
   disposable profile directory with symlink/junction checks.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from itertools import count
from pathlib import Path

import websocket


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_KNOWN_BROWSERS: tuple[tuple[str, str, str], ...] = (
    ("Edge", "msedge.exe", r"Microsoft\Edge\Application\msedge.exe"),
    ("Chrome", "chrome.exe", r"Google\Chrome\Application\chrome.exe"),
    ("Brave", "brave.exe", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
)
_COOKIE_DOMAIN_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+\Z"
)
_COOKIE_NAME_RE = re.compile(r"[!#$%&'*+.^_|~0-9A-Za-z\-\x60]+\Z")
_MAX_NETSCAPE_EXPIRES = 253402300799


@dataclass(frozen=True)
class PlatformLoginSpec:
    key: str
    name: str
    login_url: str
    primary_domain: str
    domains: tuple[str, ...]
    login_cookies: tuple[str, ...]


POPUP_PLATFORMS: dict[str, PlatformLoginSpec] = {
    "ks": PlatformLoginSpec(
        key="ks",
        name="快手",
        login_url="https://www.kuaishou.com/",
        primary_domain="kuaishou.com",
        domains=("kuaishou.com",),
        login_cookies=("kuaishou.server.web_st", "kuaishou.server.web_ph"),
    ),
    "dy": PlatformLoginSpec(
        key="dy",
        name="抖音",
        login_url="https://www.douyin.com/",
        primary_domain="douyin.com",
        domains=("douyin.com", "iesdouyin.com"),
        login_cookies=("sessionid", "sid_tt", "sid_guard"),
    ),
    "bili": PlatformLoginSpec(
        key="bili",
        name="B站",
        login_url="https://passport.bilibili.com/login",
        primary_domain="bilibili.com",
        domains=("bilibili.com",),
        login_cookies=("SESSDATA",),
    ),
    "youtube": PlatformLoginSpec(
        key="youtube",
        name="YouTube",
        login_url="https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F",
        primary_domain="youtube.com",
        domains=("youtube.com", "google.com"),
        login_cookies=(
            "LOGIN_INFO",
            "SAPISID",
            "__Secure-3PAPISID",
            "SID",
            "__Secure-1PSID",
            "__Secure-3PSID",
            "__Secure-1PAPISID",
        ),
    ),
}


class PlainBrowserError(Exception):
    pass


class PlainBrowserCancelled(PlainBrowserError):
    pass


class PlainBrowserEnvironmentError(PlainBrowserError):
    pass


def platform_spec(platform: str) -> PlatformLoginSpec:
    spec = POPUP_PLATFORMS.get(platform)
    if spec is None:
        raise PlainBrowserError(f"不支持的平台：{platform}")
    return spec


def domain_matches(host: str, domain: str) -> bool:
    clean_host = (host or "").strip().lstrip(".").lower()
    clean_domain = (domain or "").strip().lstrip(".").lower()
    if not clean_host or not clean_domain:
        return False
    return clean_host == clean_domain or clean_host.endswith("." + clean_domain)


def _win_app_path(exe: str) -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                value = winreg.QueryValue(key, None)
            if isinstance(value, str):
                candidate = value.strip().strip('"')
                if candidate and os.path.isfile(candidate):
                    return str(Path(candidate).resolve())
        except OSError:
            continue
    return None


def installed_chromium_browsers() -> list[tuple[str, str]]:
    """Return installed Chromium browsers on Windows as ``[(name, exe_path)]``."""
    roots = [
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        os.environ.get("LOCALAPPDATA"),
    ]
    found: list[tuple[str, str]] = []
    for name, exe, rel in _KNOWN_BROWSERS:
        path = _win_app_path(exe)
        if not path:
            for root in roots:
                if not root:
                    continue
                candidate = os.path.join(root, rel)
                if os.path.isfile(candidate):
                    path = str(Path(candidate).resolve())
                    break
        if not path:
            located = shutil.which(exe) or shutil.which(exe.removesuffix(".exe"))
            if located and os.path.isfile(located):
                path = str(Path(located).resolve())
        if path:
            found.append((name, path))
    return found


def find_chromium_browser(prefer: str = "") -> tuple[str | None, str]:
    """Return ``(exe_path, display_name)`` or ``(None, '')`` if unavailable."""
    browsers = installed_chromium_browsers()
    if not browsers:
        return None, ""
    if prefer:
        for name, path in browsers:
            if name.lower() == prefer.lower():
                return path, name
    return browsers[0][1], browsers[0][0]


def browser_launch_issue() -> str | None:
    if sys.platform != "win32":
        return None
    from local_helper.process import browser_launch_issue as check

    return check()


def filter_platform_cookies(items: list[dict], platform: str, *, now: float | None = None) -> list[dict]:
    """Filter CDP cookie dicts to allowed platform domains and non-expired entries."""
    spec = platform_spec(platform)
    current = time.time() if now is None else now
    filtered: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").strip()
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if not domain or not name or not value:
            continue
        if not any(domain_matches(domain, allowed) for allowed in spec.domains):
            continue
        if item.get("session"):
            expires = 0.0
        else:
            try:
                expires = float(item.get("expires", -1))
            except (TypeError, ValueError):
                expires = -1.0
            if expires > 0 and expires <= current:
                continue
        clean = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(item.get("path") or "/"),
            "secure": bool(item.get("secure")),
            "httpOnly": bool(item.get("httpOnly")),
            "expires": int(min(expires, _MAX_NETSCAPE_EXPIRES)) if expires > 0 else 0,
        }
        filtered.append(clean)
    return filtered


def has_platform_login_cookie(items: list[dict], platform: str) -> bool:
    """Require at least one primary-domain key session cookie for ``platform``."""
    spec = platform_spec(platform)
    return any(
        item.get("name") in spec.login_cookies
        and item.get("value")
        and domain_matches(str(item.get("domain") or ""), spec.primary_domain)
        for item in items
    )


def _is_printable_ascii(text: str) -> bool:
    return all(32 <= ord(ch) <= 126 for ch in text)


def cdp_cookies_to_netscape(items: list[dict], platform: str, *, now: float | None = None) -> str:
    """Serialize filtered CDP cookies to strict Netscape HTTP Cookie File format.

    Rows containing characters rejected by strict Netscape parsing (e.g. ``;``,
    control characters, or non-ASCII preference values) are skipped safely rather
    than breaking the entire login capture.
    """
    filtered = filter_platform_cookies(items, platform, now=now)
    lines = ["# Netscape HTTP Cookie File"]
    for item in filtered:
        domain = item["domain"].lower()
        clean_domain = domain.removeprefix(".")
        if len(domain) > 254 or not _COOKIE_DOMAIN_RE.fullmatch(clean_domain):
            continue
        name = item["name"]
        value = item["value"]
        path = item["path"] or "/"
        if not path.startswith("/"):
            path = "/" + path
        if not _COOKIE_NAME_RE.fullmatch(name):
            continue
        if ";" in value or not _is_printable_ascii(path) or not _is_printable_ascii(value):
            continue
        subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if item["secure"] else "FALSE"
        expires = str(max(0, min(int(item.get("expires") or 0), _MAX_NETSCAPE_EXPIRES)))
        prefix = "#HttpOnly_" if item.get("httpOnly") else ""
        lines.append("\t".join((prefix + domain, subdomains, path, secure, expires, name, value)))
    return "\n".join(lines) + "\n"


def _bounded_mkdtemp(root: Path, prefix: str = "popup-", attempts: int = 100) -> Path:
    for _ in range(attempts):
        candidate = root / (prefix + secrets.token_hex(8))
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return candidate
    raise PlainBrowserError("无法创建登录窗口临时目录，请清理后重试。")


def profile_processes(profile_dir: Path) -> list[tuple[int, bool]]:
    """Return ``[(pid, is_main_process)]`` for Chromium processes using ``profile_dir``."""
    if sys.platform != "win32":
        return []
    needle = str(profile_dir).replace("'", "''")
    names = " OR ".join(f"Name='{exe}'" for _, exe, _ in _KNOWN_BROWSERS)
    script = (
        f"Get-CimInstance Win32_Process -Filter \"{names}\" | "
        f"Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains('{needle}') }} | "
        "ForEach-Object { '{0} {1}' -f $_.ProcessId, ($(if ($_.CommandLine -match '--type=') { 0 } else { 1 })) }"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows: list[tuple[int, bool]] = []
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1] == "1"))
    return rows


def close_plain_profile(profile_dir: Path, *, timeout: float = 10.0) -> None:
    """Gracefully close plain browser windows for ``profile_dir`` so Cookies flush to disk."""
    if sys.platform != "win32":
        return
    procs = profile_processes(profile_dir)
    if not procs:
        return
    for pid, is_main in procs:
        if is_main:
            subprocess.run(
                ["taskkill", "/PID", str(pid)],
                capture_output=True,
                creationflags=_NO_WINDOW,
            )
    deadline = time.monotonic() + timeout
    while procs and time.monotonic() < deadline:
        time.sleep(0.4)
        procs = profile_processes(profile_dir)
    if procs:
        for pid, _ in procs:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                creationflags=_NO_WINDOW,
            )
        time.sleep(0.8)


class PlainBrowserLoginSession:
    """Own one disposable profile through Stage-1 plain login and Stage-2 headless CDP read."""

    def __init__(self, platform: str, home: Path, *, prefer_browser: str = ""):
        self.spec = platform_spec(platform)
        self.home = Path(os.path.abspath(home))
        self.prefer_browser = prefer_browser
        self.exe: str | None = None
        self.browser_name: str = ""
        self.profile: Path | None = None
        self.plain_process = None
        self.opened_at: float = 0.0
        self._lock = threading.RLock()
        self._cleaned = False

    def plain_arguments(self, executable: str, profile: Path) -> list[str]:
        """Stage-1 plain browser flags: ZERO debugging port, ZERO incognito."""
        return [
            executable,
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--new-window",
            self.spec.login_url,
        ]

    def headless_arguments(self, executable: str, profile: Path) -> list[str]:
        """Stage-2 brief headless CDP flags for decrypting cookies from the closed profile."""
        return [
            executable,
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            "--headless=new",
            "--disable-gpu",
            "--mute-audio",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "about:blank",
        ]

    def open_plain(self, cancelled: threading.Event) -> str:
        """Launch Stage-1 visible plain browser window. Returns browser display name."""
        if cancelled.is_set():
            raise PlainBrowserCancelled("已取消登录。")
        issue = browser_launch_issue()
        if issue:
            raise PlainBrowserEnvironmentError(issue)
        exe, name = find_chromium_browser(self.prefer_browser)
        if not exe:
            raise PlainBrowserEnvironmentError("未找到 Microsoft Edge、Google Chrome 或 Brave 浏览器，请先安装其中一个浏览器。")
        root = self.home / "sessions"
        try:
            root.mkdir(parents=True, exist_ok=True)
            profile = _bounded_mkdtemp(root, prefix="popup-")
        except PermissionError as exc:
            raise PlainBrowserError("登录窗口目录不可写，请检查磁盘权限后重试。") from exc
        except FileExistsError as exc:
            raise PlainBrowserError("登录窗口目录创建失败：路径被文件占用，请清理后重试。") from exc

        args = self.plain_arguments(exe, profile)
        with self._lock:
            self.exe = exe
            self.browser_name = name
            self.profile = profile
            if sys.platform == "win32":
                from local_helper.process import OwnedProcess

                self.plain_process = OwnedProcess(args)
            else:
                self.plain_process = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            self.opened_at = time.monotonic()
        return name

    def is_plain_open(self) -> bool:
        """Check whether the Stage-1 plain browser window is still running."""
        with self._lock:
            profile = self.profile
            proc = self.plain_process
        if profile is None:
            return False
        if sys.platform == "win32":
            procs = profile_processes(profile)
            if any(is_main for _, is_main in procs):
                return True
            # During the very first seconds after launch, WMI may not yet list the relaunched child.
            if proc is not None and proc.poll() is None:
                return True
            return False
        return proc is not None and proc.poll() is None

    def close_plain(self, *, timeout: float = 10.0) -> None:
        """Gracefully close Stage-1 plain browser so Cookies flush to SQLite."""
        with self._lock:
            profile = self.profile
            proc = self.plain_process
            self.plain_process = None
        if profile is not None:
            close_plain_profile(profile, timeout=timeout)
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=3)
            except OSError:
                pass
            finally:
                if hasattr(proc, "close"):
                    proc.close()

    def _read_cdp_cookies_once(self, cancelled: threading.Event) -> list[dict]:
        if self.exe is None or self.profile is None:
            raise PlainBrowserError("登录窗口尚未初始化。")
        port_file = self.profile / "DevToolsActivePort"
        try:
            port_file.unlink(missing_ok=True)
        except OSError:
            pass

        args = self.headless_arguments(self.exe, self.profile)
        if sys.platform == "win32":
            from local_helper.process import OwnedProcess

            proc = OwnedProcess(args)
        else:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        ws = None
        ids = count(1)
        try:
            deadline = time.monotonic() + 20.0
            ws_url = None
            while time.monotonic() < deadline:
                if cancelled.wait(0.15):
                    raise PlainBrowserCancelled("已取消登录。")
                if port_file.is_file():
                    try:
                        lines = port_file.read_text(encoding="utf-8").splitlines()
                        port = int(lines[0].strip())
                        path = lines[1].strip()
                        if 1 <= port <= 65535 and path.startswith("/devtools/browser/") and "?" not in path:
                            ws_url = f"ws://127.0.0.1:{port}{path}"
                            break
                    except (OSError, ValueError, IndexError):
                        pass
                if proc.poll() is not None and time.monotonic() > deadline - 16.0:
                    raise PlainBrowserError("后台读取 Cookie 时浏览器提前退出（可能配置锁尚未释放）。")
            if not ws_url:
                raise PlainBrowserError("后台读取 Cookie 超时，请重试。")

            ws = websocket.create_connection(
                ws_url,
                timeout=10,
                suppress_origin=True,
                http_no_proxy=["127.0.0.1", "localhost"],
            )
            ws.settimeout(10)
            result = _cdp_call(ws, ids, "Storage.getCookies")
            cookies = result.get("cookies")
            if not isinstance(cookies, list):
                return []
            return cookies
        finally:
            if ws is not None:
                try:
                    _cdp_call(ws, ids, "Browser.close", timeout=3.0)
                except Exception:
                    pass
                try:
                    ws.close()
                except Exception:
                    pass
            try:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            except OSError:
                pass
            finally:
                if hasattr(proc, "close"):
                    try:
                        proc.close()
                    except OSError:
                        pass
                if self.profile is not None:
                    close_plain_profile(self.profile, timeout=2.0)
                try:
                    port_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def read_cookies_after_close(self, cancelled: threading.Event) -> list[dict]:
        """Close Stage-1 browser cleanly, then read all decrypted cookies via Stage-2 headless CDP."""
        if cancelled.is_set():
            raise PlainBrowserCancelled("已取消登录。")
        self.close_plain(timeout=10.0)
        if cancelled.is_set():
            raise PlainBrowserCancelled("已取消登录。")
        last_error: Exception | None = None
        for attempt in range(3):
            if cancelled.is_set():
                raise PlainBrowserCancelled("已取消登录。")
            try:
                return self._read_cdp_cookies_once(cancelled)
            except PlainBrowserCancelled:
                raise
            except (PlainBrowserError, OSError, websocket.WebSocketException) as exc:
                last_error = exc
                if attempt < 2:
                    if cancelled.wait(1.2 + attempt * 0.6):
                        raise PlainBrowserCancelled("已取消登录。") from None
        raise PlainBrowserError(f"无法读取浏览器 Cookie：{last_error}") from last_error

    def _profile_to_remove(self) -> Path | None:
        if self.profile is None:
            return None
        home = Path(os.path.abspath(self.home))
        root = home / "sessions"
        target = Path(os.path.abspath(self.profile))
        if target.parent != root or not target.name.startswith("popup-"):
            raise PlainBrowserError("临时浏览器目录异常，已停止清理。")
        for directory in (home, root, target):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return None
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or directory.resolve() != directory
            ):
                raise PlainBrowserError("临时浏览器目录异常，已停止清理。")
        return target

    def _cleanup_profile(self) -> None:
        last_error = None
        for attempt in range(25):
            try:
                target = self._profile_to_remove()
                if target is None:
                    return
                shutil.rmtree(target)
            except OSError as exc:
                last_error = exc
            try:
                if self._profile_to_remove() is None:
                    return
            except OSError as exc:
                last_error = exc
            if attempt < 24:
                time.sleep(0.35)
        raise PlainBrowserError("临时浏览器目录未能清理，请关闭残留浏览器窗口后检查目录。") from last_error

    def close(self) -> None:
        """Terminate any browser process and remove the disposable profile directory."""
        with self._lock:
            if self._cleaned:
                return
            self._cleaned = True
        try:
            self.close_plain(timeout=5.0)
        finally:
            self._cleanup_profile()


def _cdp_call(ws, ids: count, method: str, params: dict | None = None, *, timeout: float = 10.0) -> dict:
    message_id = next(ids)
    ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = json.loads(ws.recv())
        if message.get("id") != message_id:
            continue
        if "error" in message:
            raise PlainBrowserError(f"CDP 调用失败（{method}）")
        result = message.get("result")
        return result if isinstance(result, dict) else {}
    raise PlainBrowserError(f"CDP 响应超时（{method}）")
