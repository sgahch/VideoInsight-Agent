from __future__ import annotations

import base64
import itertools
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from contextlib import contextmanager
from contextvars import copy_context
from urllib.parse import urlsplit, urlunsplit

import httpx
import websocket

from app.adapters.downloader import cookie_storage_path
from app.account_auth import is_account_owner
from app.config import Settings
from app.cookies import LOGIN_COOKIE_NAMES, clear_douyin_login_cookies, is_douyin_domain, save_douyin_login_cookies


SESSION_SECONDS = 180
PAGE_LOAD_SECONDS = 75
POLL_SECONDS = 2
TERMINAL = {"confirmed", "expired", "cancelled", "failed"}
PNG_PREFIX = "data:" + "image/png;" + "base64,"
LOGGER = logging.getLogger("uvicorn.error")
REMOTE_VERIFICATION_MESSAGE = (
    "抖音要求安全验证。请先在手机抖音里完成验证，页面会继续检测。"
    "如果必须在浏览器填写验证码，请使用本机抖音登录窗口完成后导入授权。"
)
PAGE_STATE = r"""(() => {
    const box = document.querySelector('#douyin_login_comp_scan_code_qrcode');
    const img = box?.querySelector('img');
    const root = document.querySelector('#douyin_login_comp_scan_code_login_content')
        || document.querySelector('#douyin_login_comp_scan_code')
        || box?.parentElement?.parentElement;
    const visible = (node) => {
        if (!node) return false;
        const rect = node.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && getComputedStyle(node).visibility === 'visible';
    };
    const text = (root?.innerText || '').slice(0, 3000);
    const otp = !visible(img) && [...document.querySelectorAll('input[autocomplete="one-time-code"], input[placeholder*="验证码"], input[aria-label*="验证码"]')].some(visible);
    const douyinPage = location.protocol === 'https:' && (location.hostname === 'douyin.com' || location.hostname.endsWith('.douyin.com'));
    const challengeTitle = douyinPage && /验证码|安全验证|人机验证|短信验证|手机号验证/.test(document.title);
    const challenge = challengeTitle || (visible(root) && /请完成.*验证|安全验证|滑块验证|短信验证|手机号验证|验证手机号|验证失败/.test(text));
    let authenticated = false;
    if (douyinPage) {
        try { authenticated = localStorage.getItem('HasUserLogin') === '1'; } catch (_) {}
    }
    return {
        image: img?.src?.startsWith('data:image/png;base64,') ? img.src : null,
        login_visible: !!root && root.getBoundingClientRect().width > 0,
        scanned: /扫码成功|扫描成功|已扫码|扫码已完成|请在手机(?:抖音)?上确认|请在抖音.*确认/.test(text),
        confirming: /登录成功|授权成功|正在登录|登录中/.test(text),
        expired: /二维码已失效|二维码已过期|点击刷新/.test(text),
        verification: challenge || otp,
        code_only_verification: otp && !challenge,
        authenticated,
        rejected: /已取消登录|登录已取消|授权已取消|已拒绝登录|已拒绝授权/.test(text),
        login_error: /登录失败|授权失败|登录异常|操作过于频繁|系统繁忙|网络异常/.test(text)
    };
})()"""
OPEN_LOGIN = r"""(() => {
    const login = [...document.querySelectorAll('p,button,span')].find(
        e => e.textContent.trim() === '登录' && e.getBoundingClientRect().width > 0
    );
    if (!login) return false;
    login.click();
    return true;
})()"""


class RemoteQRLoginError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class RemotePageChanging(RemoteQRLoginError):
    """The login document changed during a CDP evaluation."""


class BrowserConnection:
    """A private browser connection; each login owns a disposable context."""

    def __init__(self, endpoint: str):
        address = urlsplit(endpoint)
        if address.scheme not in {"http", "https"} or not address.hostname or address.username or address.query or address.fragment:
            raise RemoteQRLoginError("扫码浏览器地址配置无效，请联系管理员。")
        with httpx.Client(trust_env=False, timeout=8) as client:
            response = client.get(endpoint.rstrip("/") + "/json/version", headers={"Host": "localhost"})
            response.raise_for_status()
            path = urlsplit(response.json()["webSocketDebuggerUrl"]).path
        if not path.startswith("/devtools/browser/"):
            raise RemoteQRLoginError("扫码浏览器连接异常，请重新尝试。")
        url = urlunsplit(("wss" if address.scheme == "https" else "ws", address.netloc, path, "", ""))
        self.ws = websocket.create_connection(
            url, timeout=8, suppress_origin=True, host="localhost",
            http_no_proxy=[address.hostname],
        )
        self.ids = itertools.count(1)
        self.context: str | None = None
        self.target: str | None = None
        self.session: str | None = None
        self.login_opened = False
        self.verification_target: str | None = None
        self.view_key = None
        self.view_token = None

    def call(self, method: str, params: dict | None = None, *, page: bool = False,
             session_id: str | None = None) -> dict:
        number = next(self.ids)
        command = {"id": number, "method": method, "params": params or {}}
        if page or session_id:
            command["sessionId"] = session_id or self.session
        self.ws.send(json.dumps(command))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            response = json.loads(self.ws.recv())
            if response.get("id") == number:
                if "error" in response:
                    message = response["error"].get("message", "").casefold()
                    if method == "Runtime.evaluate" and any(reason in message for reason in (
                        "execution context was destroyed", "cannot find context", "cannot find default execution context",
                    )):
                        raise RemotePageChanging("正在切换抖音验证页面。")
                    raise RemoteQRLoginError("扫码浏览器响应异常，请刷新二维码重试。")
                return response.get("result", {})
        raise RemoteQRLoginError("扫码浏览器响应超时，请刷新二维码重试。")

    def open(self) -> None:
        self.context = self.call("Target.createBrowserContext", {"disposeOnDetach": True})["browserContextId"]
        self.target = self.call("Target.createTarget", {
            "url": "about:blank", "browserContextId": self.context,
        })["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
        self.call("Page.enable", page=True)
        self.call("Network.enable", page=True)
        self.call("Network.setBlockedURLs", {
            "urls": ["*.mp4*", "*.m3u8*", "*douyinpic.com*", "*douyincdn.com*"],
        }, page=True)
        self.call("Emulation.setDeviceMetricsOverride", {
            "width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False,
        }, page=True)
        self.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, page=True)

    def cookies(self) -> list[dict]:
        values = self.call("Storage.getCookies", {"browserContextId": self.context}).get("cookies", [])
        return [
            item for item in values
            if is_douyin_domain(str(item.get("domain", ""))) and item.get("value")
            and (item.get("expires", -1) <= 0 or item["expires"] > time.time())
        ]

    def _page_state(self, session_id: str | None = None) -> dict:
        route = {"session_id": session_id} if session_id else {"page": True}
        result = self.call("Runtime.evaluate", {"expression": PAGE_STATE, "returnByValue": True}, **route)
        if result.get("exceptionDetails"):
            raise RemoteQRLoginError("登录页面状态读取失败，请刷新二维码重试。")
        return result.get("result", {}).get("value") or {}

    def state(self) -> dict:
        state = self._page_state()
        self.verification_target = self.target if state.get("verification") else None
        if self.context and self.verification_target is None:
            for target in self.call("Target.getTargets").get("targetInfos", []):
                if target.get("browserContextId") != self.context or target.get("type") != "page":
                    continue
                target_id = target["targetId"]
                if target_id == self.target or not self._login_view_url(target.get("url", "")):
                    continue
                try:
                    popup = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
                    try:
                        popup_state = self._page_state(popup)
                    finally:
                        self.call("Target.detachFromTarget", {"sessionId": popup})
                except RemotePageChanging:
                    raise
                except RemoteQRLoginError:
                    continue  # Douyin may have just closed this verification window.
                if popup_state.get("verification"):
                    self.verification_target = target_id
                    state = popup_state
                    break
                if popup_state.get("authenticated"):
                    state["authenticated"] = True
        if state.get("image") or state.get("login_visible") or state.get("verification"):
            self.login_opened = True
        # A disappearing QR is part of authorization, not a reason to reopen login.
        if not self.login_opened:
            opened = self.call("Runtime.evaluate", {
                "expression": OPEN_LOGIN, "returnByValue": True,
            }, page=True)
            self.login_opened = bool(opened.get("result", {}).get("value"))
        return state

    def close(self) -> None:
        try:
            if self.context:
                self.ws.settimeout(2)
                self.call("Target.disposeBrowserContext", {"browserContextId": self.context})
        except Exception:
            pass
        finally:
            self.ws.close()

    @contextmanager
    def _login_view_page(self):
        targets = self.call("Target.getTargets").get("targetInfos", [])
        pages = [item for item in targets if self.context and item.get("browserContextId") == self.context
                 and item.get("type") == "page" and self._login_view_url(item.get("url", ""))]
        if not pages:
            raise RemotePageChanging("抖音登录画面正在加载。")
        target = next((item for item in pages if item["targetId"] == self.verification_target), None)
        if target is None:
            target = next((item for item in reversed(pages) if item["targetId"] != self.target), pages[0])
        popup = target["targetId"] != self.target
        session = (self.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})["sessionId"]
                   if popup else self.session)
        try:
            yield target["targetId"], session
        finally:
            if popup:
                self.call("Target.detachFromTarget", {"sessionId": session})

    @staticmethod
    def _login_view_url(url: str) -> bool:
        uri = urlsplit(url)
        return uri.scheme == "https" and is_douyin_domain(uri.hostname or "")

    def _view_geometry(self, target, session):
        result = self.call("Runtime.evaluate", {
            "expression": "({url: location.href, width: innerWidth, height: innerHeight})", "returnByValue": True,
        }, session_id=session).get("result", {}).get("value") or {}
        width, height = result.get("width", 0), result.get("height", 0)
        if not self._login_view_url(result.get("url", "")) or not (1 <= width <= 1920 and 1 <= height <= 1440):
            raise RemotePageChanging("抖音登录画面正在切换。")
        return target, result["url"], width, height

    def login_frame(self):
        with self._login_view_page() as (target, session):
            key = self._view_geometry(target, session)
            data = self.call("Page.captureScreenshot", {"format": "jpeg", "quality": 75,
                             "captureBeyondViewport": False}, session_id=session).get("data", "")
            if not data or len(data) > 1_500_000 or key != self._view_geometry(target, session):
                raise RemotePageChanging("抖音登录画面正在刷新。")
            if self.view_key != key:
                self.view_key, self.view_token = key, uuid.uuid4().hex
            return {"image": "data:image/jpeg;base64," + data, "frame": self.view_token}

    def login_input(self, action):
        with self._login_view_page() as (target, session):
            key = self._view_geometry(target, session)
            if action.frame != self.view_token or key != self.view_key:
                raise RemotePageChanging("抖音登录画面已切换，请在新画面上重试。")
            if action.kind in {"click", "scroll"}:
                x, y = action.x * (key[2] - 1), action.y * (key[3] - 1)
                params = {"x": x, "y": y}
                if action.kind == "scroll":
                    params.update(type="mouseWheel", deltaX=0, deltaY=action.delta)
                    self.call("Input.dispatchMouseEvent", params, session_id=session)
                else:
                    for phase in ("mousePressed", "mouseReleased"):
                        self.call("Input.dispatchMouseEvent", {**params, "type": phase, "button": "left", "clickCount": 1},
                                  session_id=session)
            elif action.kind == "text":
                self.call("Input.insertText", {"text": action.text.get_secret_value()}, session_id=session)
            else:
                code = {"Backspace": 8, "Tab": 9, "Enter": 13, "Escape": 27}[action.key]
                params = {"key": action.key, "code": action.key, "windowsVirtualKeyCode": code}
                press = {"type": "keyDown", "text": "\r"} if action.key == "Enter" else {"type": "rawKeyDown"}
                self.call("Input.dispatchKeyEvent", {**params, **press}, session_id=session)
                self.call("Input.dispatchKeyEvent", {**params, "type": "keyUp"}, session_id=session)


@dataclass
class LoginSession:
    owner: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.monotonic)
    status: str = "starting"
    message: str = "正在加载抖音登录二维码..."
    image: str | None = None
    authorization_started: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)


class RemoteQRLoginManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.current: LoginSession | None = None
        self.sessions: dict[str, LoginSession] = {}

    def start(self, runtime_settings: Settings, owner: str) -> dict[str, object]:
        with self.lock:
            current = self.current
            if current and current.thread and current.thread.is_alive():
                if current.owner == owner and current.status not in TERMINAL:
                    return self._payload(current)
                raise RemoteQRLoginError("已有扫码会话正在处理，请稍后重试。", 409)
            session = LoginSession(owner)
            context = copy_context()
            session.thread = threading.Thread(
                target=context.run, args=(self._run, session, runtime_settings), name="cookie-qr-login", daemon=True,
            )
            # Retain completed results so another user's login cannot hide success.
            for key, previous in list(self.sessions.items()):
                if previous.status in TERMINAL and time.monotonic() - previous.started > 600:
                    del self.sessions[key]
            while len(self.sessions) >= 64:
                del self.sessions[next(iter(self.sessions))]
            self.sessions[session.session_id] = session
            self.current = session
            session.thread.start()
            return self._payload(session)

    def status(self, session_id: str, owner: str) -> dict[str, object]:
        with self.lock:
            return self._payload(self._owned(session_id, owner))

    def cancel(self, session_id: str, owner: str) -> dict[str, object]:
        with self.lock:
            session = self._owned(session_id, owner)
            if session.status not in TERMINAL:
                session.cancel.set()
                self._update(session, "cancelled", "已取消扫码登录。")
            thread = session.thread
        if thread:
            thread.join(timeout=12)
        with self.lock:
            return self._payload(session)

    def shutdown(self) -> None:
        with self.lock:
            session = self.current
        if session:
            self.cancel(session.session_id, session.owner)

    def clear_cookies(self, runtime_settings: Settings, owner: str | None) -> int:
        # Serialize with QR saves so an in-flight confirmation cannot restore a cleared login.
        with self.lock:
            for session in self.sessions.values():
                if session.owner == owner or (owner is None and not is_account_owner(session.owner)):
                    session.cancel.set()
                    self._update(session, "cancelled", "本账号登录态已清除，请重新扫码。")
            return clear_douyin_login_cookies(cookie_storage_path(runtime_settings))

    def _owned(self, session_id: str, owner: str) -> LoginSession:
        session = self.sessions.get(session_id)
        if not session or session.owner != owner:
            raise RemoteQRLoginError("二维码会话不存在或已结束，请重新生成。", 404)
        return session

    def _payload(self, session: LoginSession) -> dict[str, object]:
        return {
            "session_id": session.session_id, "status": session.status,
            "completed": session.status == "confirmed", "message": session.message,
            "qr_image_url": session.image,
            "expires_in": max(0, int(SESSION_SECONDS - (time.monotonic() - session.started))),
        }

    def _update(self, session: LoginSession, status: str, message: str, image: str | None = None) -> None:
        with self.lock:
            if session.cancel.is_set() and status != "cancelled":
                return
            if status in {"scanned", "confirming", "verifying"} and session.authorization_started is None:
                session.authorization_started = time.monotonic()
            if session.status != status:
                LOGGER.info(
                    "douyin_qr session=%s state=%s elapsed_s=%d",
                    session.session_id[:8], status, time.monotonic() - session.started,
                )
            session.status, session.message = status, message
            if status in TERMINAL or status == "verifying":
                session.image = None
            elif image:
                session.image = image

    def _run(self, session: LoginSession, runtime_settings: Settings) -> None:
        browser = None
        verification_seen = False
        try:
            browser = BrowserConnection(runtime_settings.cookie_qr_browser_url or "")
            browser.open()
            while not session.cancel.is_set():
                elapsed = time.monotonic() - session.started
                if elapsed >= SESSION_SECONDS:
                    message = "扫码后仍未收到有效登录态，本次授权未完成，请重新扫码。"
                    if session.authorization_started is None:
                        message = "二维码已过期，请点击刷新。"
                    self._update(session, "expired", message)
                    return
                try:
                    state = browser.state()
                    cookies = [] if state.get("verification") else browser.cookies()
                    has_login = any(cookie["name"] in LOGIN_COOKIE_NAMES for cookie in cookies)
                    if has_login:
                        state = browser.state()
                except (websocket.WebSocketTimeoutException, RemotePageChanging):
                    session.cancel.wait(POLL_SECONDS)
                    continue
                if state.get("verification"):
                    verification_seen = True
                    self._update(session, "verifying", REMOTE_VERIFICATION_MESSAGE)
                    session.cancel.wait(POLL_SECONDS)
                    continue
                if has_login and (not verification_seen or state.get("authenticated")):
                    with self.lock:
                        if session.cancel.is_set():
                            return
                        try:
                            save_douyin_login_cookies(cookie_storage_path(runtime_settings), cookies)
                        except OSError as exc:
                            raise RemoteQRLoginError("已收到抖音登录态，但服务器保存失败，请联系管理员处理。") from exc
                        self._update(session, "confirmed", "登录成功，Cookies 已自动保存。")
                    return
                image = state.get("image")
                if image:
                    # Only accept a bounded PNG from the owned login component.
                    if not isinstance(image, str) or not image.startswith(PNG_PREFIX) or len(image) > 350_000:
                        raise RemoteQRLoginError("平台返回的二维码无效，请刷新重试。")
                    raw = base64.b64decode(image.removeprefix("data:image/png;base64,"), validate=True)
                    if not image.startswith("data:image/png;base64,") or not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > 256_000:
                        raise RemoteQRLoginError("平台返回的二维码无效，请刷新重试。")
                if state.get("expired") and not verification_seen:
                    self._update(session, "expired", "二维码已过期，请点击刷新。")
                    return
                if state.get("rejected"):
                    raise RemoteQRLoginError("本次抖音登录授权已取消，请重新扫码。")
                if state.get("login_error"):
                    raise RemoteQRLoginError("抖音未能完成本次登录，请稍后重新扫码。")
                if state.get("scanned"):
                    message = "已扫码，请在抖音 App 中确认登录。"
                    if session.authorization_started is not None and time.monotonic() - session.authorization_started > 15:
                        message = "已扫码；若已在手机上确认，请稍候，正在等待抖音返回登录结果。"
                    self._update(session, "scanned", message, image)
                elif state.get("confirming") or session.status == "verifying" or (session.image and not image):
                    message = "登录页面已更新，正在核验抖音返回的登录结果，请勿重复扫码或刷新。"
                    if session.authorization_started is not None and time.monotonic() - session.authorization_started > 20:
                        message = "尚未收到有效登录态，请检查抖音 App 是否需要额外验证；本页会继续检测。"
                    self._update(session, "confirming", message)
                elif image and session.status not in {"scanned", "confirming"}:
                    self._update(session, "waiting", "使用抖音 App 扫码，并在手机上确认登录。", image)
                elif elapsed > PAGE_LOAD_SECONDS and session.authorization_started is None and not session.image:
                    raise RemoteQRLoginError("抖音二维码加载失败，请刷新重试；平台可能暂时限制了服务器访问。")
                session.cancel.wait(POLL_SECONDS)
        except Exception as exc:
            if not session.cancel.is_set():
                LOGGER.warning(
                    "douyin_qr session=%s error_type=%s",
                    session.session_id[:8], type(exc.__cause__ or exc).__name__,
                )
                message = str(exc) if isinstance(exc, RemoteQRLoginError) else "扫码登录暂时不可用，请刷新重试；若持续失败请联系管理员。"
                self._update(session, "failed", message)
        finally:
            if browser:
                browser.close()


remote_qr_manager = RemoteQRLoginManager()
