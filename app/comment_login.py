"""Temporary Douyin and Bilibili login sessions for comment collection."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
import websocket
from uuid import uuid4
from urllib.parse import urlsplit

from fastapi import HTTPException

from crawler_service.credentials import CredentialStore, cookie_expiry
from app.cookies import is_douyin_domain
from app.remote_qr import BrowserConnection, PAGE_STATE, RemotePageChanging, RemoteQRLoginError
from local_helper.core import (
    BILIBILI_LOGIN_URL,
    DedicatedBrowser,
    HelperError,
    BrowserEnvironmentError,
    bilibili_cookie_valid,
    bilibili_login_cookies,
    douyin_login_cookies,
)

TERMINAL = {"confirmed", "cancelled", "expired", "failed", "sync_failed", "cleanup_failed"}
PLATFORM_LABELS = {"dy": "抖音", "bili": "B站"}
PNG_PREFIX = "data:image/png;base64,"
BILIBILI_QR = r"""(() => {
    const node = document.querySelector('.qrcode-img canvas, .qrcode-img img, canvas.qrcode-img, img.qrcode-img, .qrcode canvas, .qrcode img');
    if (!node || !node.getBoundingClientRect().width) return null;
    if (node instanceof HTMLCanvasElement) return node.toDataURL('image/png');
    return node instanceof HTMLImageElement ? node.src : null;
})()"""


def _login_page_value(browser, hostname, expression):
    targets = browser.call("Target.getTargets").get("targetInfos", [])
    target = next((item for item in targets if item.get("type") == "page"
                   and urlsplit(item.get("url", "")).hostname == hostname), None)
    if not target:
        return None
    return _target_page_value(browser, target["targetId"], expression)


def _target_page_value(browser, target_id, expression):
    session = browser.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
    try:
        result = browser.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session_id=session)
        return result.get("result", {}).get("value")
    finally:
        browser.call("Target.detachFromTarget", {"sessionId": session})


class TemporaryDouyinBrowser(DedicatedBrowser):
    def __init__(self, home=None):
        super().__init__(home, url="https://www.douyin.com/user/self")
        self.login_opened = False
        self.login_attempted = False

    def arguments(self, executable):
        arguments = super().arguments(executable)
        arguments.insert(-1, "--incognito")
        return arguments

    def cookies(self):
        # Incognito windows have a separate in-memory browser context.
        targets = self.call("Target.getTargets").get("targetInfos", [])
        contexts = {item.get("browserContextId") for item in targets}
        items = []
        for context in contexts:
            params = {"browserContextId": context} if context else {}
            items.extend(self.call("Storage.getCookies", params).get("cookies", []))
        cookies = douyin_login_cookies(items)
        if not cookies and not self.login_opened and not self.login_attempted:
            target = next((item for item in targets if item.get("type") == "page"
                           and urlsplit(item.get("url", "")).hostname == "www.douyin.com"), None)
            if target:
                self.login_attempted = True
                try:
                    self._show_login(target["targetId"])
                except Exception:
                    # The user can still open the platform login UI in this window.
                    # Page automation is optional; browser-level Cookie polling continues.
                    pass
        return cookies

    def _show_login(self, target):
        if self.login_opened:
            return
        from app.remote_qr import OPEN_LOGIN
        session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        try:
            # Reuse the existing page login opener. Never reopen a disappearing QR after scanning.
            expression = "(() => { const root=document.querySelector('#douyin_login_comp_scan_code'); if(root && root.getBoundingClientRect().width>0)return true; return " + OPEN_LOGIN + "; })()"
            result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session_id=session)
            self.login_opened = bool(result.get("result", {}).get("value"))
        finally:
            self.call("Target.detachFromTarget", {"sessionId": session})

    def login_state(self):
        current = None
        for target in self.call("Target.getTargets").get("targetInfos", []):
            host = urlsplit(target.get("url", "")).hostname or ""
            if target.get("type") != "page" or not is_douyin_domain(host):
                continue
            try:
                state = _target_page_value(self, target["targetId"], PAGE_STATE)
            except HelperError:
                continue  # A verification tab may close while we read it.
            if state is not None:
                if state.get("verification"):
                    return state
                if current is None or state.get("authenticated") or (state.get("image") and not current.get("authenticated")):
                    current = state
        return current


class TemporaryBilibiliBrowser(DedicatedBrowser):
    """B站扫码登录专用无痕窗口，打开 passport.bilibili.com/login。"""

    def __init__(self, home: Path | None = None):
        super().__init__(home=home, url=BILIBILI_LOGIN_URL)

    def arguments(self, executable):
        arguments = super().arguments(executable)
        arguments.insert(-1, "--incognito")
        return arguments

    def cookies(self):
        contexts = {item.get("browserContextId") for item in self.call("Target.getTargets").get("targetInfos", [])}
        items = []
        for context in contexts:
            params = {"browserContextId": context} if context else {}
            items.extend(self.call("Storage.getCookies", params).get("cookies", []))
        return bilibili_login_cookies(items)

    def qr_image(self):
        return _login_page_value(self, "passport.bilibili.com", BILIBILI_QR)


class RemoteCommentDouyinBrowser:
    def __init__(self, endpoint):
        self.connection = BrowserConnection(endpoint)
        self.lock = threading.RLock()
        self.closed = False

    def open(self, _cancelled):
        self.connection.open()

    def cookies(self):
        with self.lock:
            return self.connection.cookies()

    def login_state(self):
        with self.lock:
            return self.connection.state()

    def view(self, action=None):
        with self.lock:
            if self.closed:
                raise HTTPException(409, "本次抖音登录已结束。")
            if action is None:
                return self.connection.login_frame()
            self.connection.login_input(action)
            return {"ok": True}

    def close(self):
        with self.lock:
            self.closed = True
            self.connection.close()


@dataclass
class Session:
    id: str
    owner: str
    deadline: float
    platform: str = "dy"
    remote: bool = False
    status: str = "starting"
    message: str = "正在打开抖音登录窗口…"
    qr_image_url: str | None = field(default=None, repr=False)
    cancelled: threading.Event = field(default_factory=threading.Event, repr=False)
    browser: RemoteCommentDouyinBrowser | None = field(default=None, repr=False)
    validate: Callable[[], bool] | None = field(default=None, repr=False)
    comment_job: tuple[str, Callable[[], bool]] | None = field(default=None, repr=False)
    resumed_comment_job_id: str | None = None


class LoginManager:
    def __init__(self, *, browser_factory=None, interval=1, ttl=300):
        self.browser_factory = browser_factory
        self.interval, self.ttl = interval, ttl
        self.guard = threading.RLock()
        self.locks, self.sessions, self.latest_ids = {}, {}, {}

    def _lock(self, owner):
        with self.guard:
            return self.locks.setdefault(owner, threading.RLock())

    def _payload(self, session):
        data = {"session_id": session.id, "status": session.status, "message": session.message,
                "completed": session.status == "confirmed", "expires_in": max(0, int(session.deadline-time.monotonic()))}
        if session.remote:
            data["browser_mode"] = "remote"
            data["browser_view_available"] = session.browser is not None and session.status not in TERMINAL
        if session.resumed_comment_job_id:
            data["resumed_comment_job_id"] = session.resumed_comment_job_id
        if session.status == "waiting" and session.qr_image_url:
            data["qr_image_url"] = session.qr_image_url
        return data

    def latest(self, owner, platform="dy"):
        with self._lock(owner):
            sid = self.latest_ids.get((owner, platform))
            session = self.sessions.get(sid)
            return self._payload(session) if session else None

    def status(self, sid, owner):
        with self._lock(owner):
            session = self.sessions.get(sid)
            if not session or session.owner != owner:
                raise HTTPException(404, "登录会话不存在。")
            return self._payload(session)

    def start(self, owner, vault, sync, validate, platform="dy", *, remote_browser_url=None, comment_job=None):
        with self._lock(owner):
            current = self.latest(owner, platform)
            if current and current["status"] not in TERMINAL:
                session = self.sessions[current["session_id"]]
                if comment_job and session.comment_job is None:
                    session.comment_job = comment_job
                return current
            with self.guard:
                if sum(s.status not in TERMINAL for s in self.sessions.values()) >= 3:
                    raise HTTPException(409, "本机已有登录窗口，请完成或取消后再试。")
                # Bound in-memory history; confirmed credentials themselves live in SQLite.
                for sid, session in list(self.sessions.items()):
                    if session.status in TERMINAL and session.deadline < time.monotonic()-300:
                        self.sessions.pop(sid, None)
                session = Session(uuid4().hex, owner, time.monotonic()+self.ttl,
                                  platform=platform, remote=bool(remote_browser_url), validate=validate, comment_job=comment_job)
                session.message = ("正在加载抖音授权二维码…" if session.remote
                                   else f"正在打开{PLATFORM_LABELS.get(platform, platform)}登录窗口…")
                self.sessions[session.id] = session
                self.latest_ids[(owner, platform)] = session.id
            threading.Thread(target=self._run, args=(session, vault, sync, validate, remote_browser_url), daemon=True,
                             name=f"comment-{platform}-login").start()
            return self._payload(session)

    def _active_view_browser(self, sid, owner):
        session = self.sessions.get(sid)
        if not session or session.owner != owner:
            raise HTTPException(404, "登录会话不存在。")
        if not session.browser or session.status in TERMINAL or session.cancelled.is_set() or time.monotonic() >= session.deadline:
            raise HTTPException(409, "本次抖音登录画面暂不可用。")
        if not session.validate or not session.validate():
            raise HTTPException(401, "网站登录已变更，请重新登录。")
        return session.browser

    def view(self, sid, owner, action=None):
        try:
            with self._lock(owner):
                browser = self._active_view_browser(sid, owner)
                if action is not None:
                    return browser.view(action)
            # A slow screenshot must not hold up status requests or cancellation.
            frame = browser.view()
            with self._lock(owner):
                self._active_view_browser(sid, owner)
            return frame
        except websocket.WebSocketConnectionClosedException:
            raise HTTPException(503, "抖音登录浏览器连接已断开，请重新扫码。") from None
        except websocket.WebSocketTimeoutException:
            raise HTTPException(503, "抖音登录画面响应超时，正在重试。") from None
        except (websocket.WebSocketException, RemoteQRLoginError):
            raise HTTPException(409, "抖音登录画面正在切换，稍后会刷新。") from None

    def attach_comment(self, sid, owner, comment_job):
        with self._lock(owner):
            self.status(sid, owner)
            session = self.sessions[sid]
            if session.platform != "dy" or session.status in TERMINAL or time.monotonic() >= session.deadline:
                raise HTTPException(409, "本次抖音登录已结束。")
            if session.comment_job is None:
                session.comment_job = comment_job
            return self._payload(session)

    def cancel(self, sid, owner):
        with self._lock(owner):
            self.status(sid, owner)
            session = self.sessions[sid]
            if session.status not in TERMINAL:
                session.cancelled.set()
                session.status, session.message = "cancelled", "已取消，正在关闭登录窗口并清理临时资料。"
            return self._payload(session)

    @contextmanager
    def invalidating(self, owner):
        # Always acquire this before a database transaction (same order as completion).
        with self._lock(owner):
            with self.guard:
                sessions = list(self.sessions.values())
            for session in sessions:
                if session.owner == owner:
                    session.cancelled.set()
                    if session.status not in TERMINAL:
                        session.status, session.message = "cancelled", "登录已取消，请重新扫码。"
            yield

    def sync(self, owner, vault, callback, platform="dy"):
        with self._lock(owner):
            if platform != "dy":
                raise HTTPException(409, "该平台登录态直接同步评论服务，无需重试。")
            sid = self.latest_ids.get((owner, platform))
            session = self.sessions.get(sid)
            if session and session.status not in TERMINAL:
                raise HTTPException(409, "抖音登录仍在进行，请先完成当前验证。")
            value = vault.load(owner, "dy")
            if not value:
                raise HTTPException(409, "抖音授权已过期，请重新扫码。")
            if value["status"] == "pending_sync":
                try:
                    callback(value["content"], value["expires_at"])
                except Exception:
                    raise HTTPException(503, "授权已保存到数据库，评论服务暂不可用，请重试同步。") from None
                vault.set_status(owner, "dy", "active", value["revision"])
            if session and session.status == "sync_failed":
                self._resume_comment(session)
                session.status, session.message = "confirmed", "抖音授权已保存到当前账号数据库，并同步评论服务。"
                return self._payload(session)
            return {"status": "confirmed", "completed": True, "message": "数据库授权已同步评论服务。"}

    def _resume_comment(self, session):
        if session.comment_job and not session.resumed_comment_job_id and session.validate and session.validate():
            job_id, resume = session.comment_job
            try:
                if resume():
                    session.resumed_comment_job_id = job_id
            except HTTPException:
                pass  # Cookie is already stored. The task can still be retried from its panel.

    def _browser_factory(self, session, vault):
        if self.browser_factory is not None:
            return self.browser_factory
        if session.platform == "bili":
            # B站窗口的临时资料目录同样落在应用数据目录下：
            # %LOCALAPPDATA%\VideoInsight\LoginHelper 在受限环境不可写，
            # 会把登录会话卡死在「正在打开…」状态。
            home = vault.path.parent / "comment-login" if vault is not None else None
            return lambda: TemporaryBilibiliBrowser(home=home)
        return lambda: TemporaryDouyinBrowser(vault.path.parent / "comment-login")

    def _run(self, session, vault, sync, validate, remote_browser_url=None):
        browser, final_status, final_message = None, "failed", "登录未完成，请重新扫码。"
        platform_label = PLATFORM_LABELS.get(session.platform, session.platform)
        verification_seen = False
        scan_started = qr_offered = False
        try:
            if session.cancelled.is_set() or not validate():
                final_status, final_message = "cancelled", "网站登录已变更，请重新登录后扫码。"
                return
            browser = (RemoteCommentDouyinBrowser(remote_browser_url) if remote_browser_url
                       else self._browser_factory(session, vault)())
            browser.open(session.cancelled)
            read_image = getattr(browser, "qr_image", None)
            read_state = getattr(browser, "login_state", None)
            with self._lock(session.owner):
                if session.cancelled.is_set():
                    final_status, final_message = "cancelled", "登录已取消。"
                    return
                session.status = "waiting"
                if session.remote:
                    session.browser = browser
                    session.message = "正在等待抖音二维码…"
                else:
                    session.message = f"{platform_label}窗口已连接，正在检测登录状态；已登录会自动保存，未登录请扫码并确认。" + ("如未显示二维码，请先点击抖音窗口中的“登录”。" if session.platform == "dy" else "")
            while time.monotonic() < session.deadline:
                if session.cancelled.is_set() or not validate():
                    final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                    return
                try:
                    state = read_state() if read_state else None
                    cookies = []
                    if not (state or {}).get("verification") and (not verification_seen or state is not None):
                        captured = browser.cookies()
                        cookies = douyin_login_cookies(captured) if session.platform == "dy" else bilibili_login_cookies(captured)
                        if cookies and read_state:
                            state = read_state()
                            if state is None or (verification_seen and not state.get("authenticated")):
                                cookies = []
                except (websocket.WebSocketTimeoutException, RemotePageChanging):
                    session.cancelled.wait(self.interval)
                    continue
                except HelperError as exc:
                    if isinstance(exc.__context__, websocket.WebSocketTimeoutException):
                        session.cancelled.wait(self.interval)
                        continue
                    raise
                if session.remote and state and (state.get("scanned") or state.get("confirming")):
                    scan_started = True
                if state and state.get("verification"):
                    if session.remote and not qr_offered and not scan_started and state.get("code_only_verification"):
                        session.cancelled.wait(self.interval)
                        continue
                    scan_started = scan_started or qr_offered
                    verification_seen = True
                    with self._lock(session.owner):
                        if not session.cancelled.is_set():
                            session.status = "verifying"
                            session.qr_image_url = None
                            session.message = (
                                "抖音要求安全验证。若提示在手机抖音里确认，请先在手机上操作。"
                                "如需输入验证码，请点击「打开抖音登录画面」，在原会话里填写。"
                            ) if session.remote else (
                                    "抖音要求二次验证。请在打开的抖音窗口中填写验证码或完成页面提示。验证成功后会自动保存。"
                            )
                    session.cancelled.wait(self.interval)
                    continue
                if cookies:
                    content = "; ".join(f"{item['name']}={item['value']}" for item in cookies)
                    if any(c in content for c in ("\r", "\n", "\x00")):
                        raise ValueError("Invalid login data")
                    if session.platform == "bili" and not bilibili_cookie_valid(content):
                        # 已抓到 SESSDATA 但接口校验未通过：继续等待扫码确认，不要急着保存。
                        session.cancelled.wait(2)
                        continue
                    # Remove the entire temporary browser before committing credentials.
                    browser.close()
                    browser = None
                    with self._lock(session.owner):
                        session.browser = None
                        if session.cancelled.is_set() or not validate():
                            final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                            return
                        if session.platform == "dy":
                            expires = cookie_expiry(cookies)
                            saved = vault.save(session.owner, "dy", content, expires_at=expires, status="pending_sync")
                            session.status, session.message = "syncing", "授权已加密保存到数据库，正在同步评论服务…"
                        else:
                            session.status, session.message = "syncing", "B站登录态已校验，正在保存到评论服务…"
                        try:
                            sync(content, None if session.platform == "bili" else cookie_expiry(cookies))
                        except Exception:
                            final_status, final_message = "sync_failed", (
                                "B站登录态已校验，但评论服务同步失败，请点击“登录B站”重试。"
                                if session.platform == "bili" else
                                "授权已保存到当前账号数据库，评论服务同步失败，请重试同步。"
                            )
                        else:
                            if session.platform == "dy":
                                vault.set_status(session.owner, "dy", "active", saved["revision"])
                                self._resume_comment(session)
                            final_status, final_message = "confirmed", (
                                "B站登录态已保存到当前账号，评论抓取可直接使用。"
                                if session.platform == "bili" else
                                "抖音授权已保存到当前账号数据库，并同步评论服务。"
                            )
                        session.status, session.message = final_status, final_message
                    return
                if session.remote and state:
                    if state.get("expired") and not scan_started:
                        final_status, final_message = "expired", "抖音二维码已过期，请重新扫码。"
                        return
                    if state.get("rejected") or state.get("login_error"):
                        raise BrowserEnvironmentError("抖音未完成本次授权，请重新扫码。")
                if read_image or read_state:
                    image = None
                    if state is not None and not any(state.get(mark) for mark in ("expired", "scanned", "confirming")):
                        image = state.get("image")
                    elif read_image:
                        try:
                            image = read_image()
                        except Exception:
                            pass  # The user can still scan in the platform window.
                    valid_qr = image if isinstance(image, str) and len(image) <= 262144 and image.startswith(PNG_PREFIX) else None
                    with self._lock(session.owner):
                        if session.cancelled.is_set():
                            continue
                        if session.remote and scan_started:
                            if (state or {}).get("scanned"):
                                session.message = "已扫码，请在手机抖音上确认登录。"
                            elif (state or {}).get("confirming"):
                                session.message = "抖音正在确认登录结果。"
                            session.status, session.qr_image_url = "verifying", None
                        else:
                            if session.remote and valid_qr:
                                qr_offered = True
                                session.status, session.message = "waiting", "请用手机抖音扫码并确认。"
                            elif session.status == "verifying" and not session.remote:
                                session.status, session.message = "waiting", "正在确认抖音登录结果。"
                            session.qr_image_url = valid_qr
                session.cancelled.wait(self.interval)
            final_status, final_message = "expired", "扫码等待已超时，请重新扫码。"
        except BrowserEnvironmentError as exc:
            final_status, final_message = "failed", str(exc)
        except websocket.WebSocketConnectionClosedException:
            final_status, final_message = "failed", "抖音登录浏览器连接已断开，请重新扫码。"
        except Exception:
            final_status, final_message = "failed", "登录窗口已关闭或授权保存失败，请重新扫码。"
        finally:
            cleanup_failed = False
            if browser:
                try:
                    browser.close()
                except Exception:
                    cleanup_failed = True
            with self._lock(session.owner):
                if session.cancelled.is_set():
                    final_status, final_message = "cancelled", "登录已取消，未继续同步。"
                if cleanup_failed:
                    final_status, final_message = "cleanup_failed", "临时登录窗口清理失败，请关闭专用窗口并重试；请检查已保存的授权状态。"
                session.qr_image_url = None
                session.browser = None
                session.status, session.message = final_status, final_message


login_manager = LoginManager()
