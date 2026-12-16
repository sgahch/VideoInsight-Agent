"""Local two-stage plain-browser popup login manager for all 4 platforms."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import sys
import threading
import time
from uuid import uuid4

from fastapi import HTTPException, Request

from app import comment_login_api
from local_helper.plain_browser import (
    PlainBrowserCancelled,
    PlainBrowserEnvironmentError,
    PlainBrowserError,
    PlainBrowserLoginSession,
    browser_launch_issue,
    cdp_cookies_to_netscape,
    filter_platform_cookies,
    find_chromium_browser,
    has_platform_login_cookie,
    platform_spec,
)


TERMINAL_STATUSES = frozenset({"confirmed", "failed", "cancelled", "expired"})


def local_popup_capabilities(request: Request) -> dict[str, object]:
    """Report whether this server process can directly open a local Windows browser popup."""
    if not comment_login_api.local_request(request):
        return {
            "local_available": False,
            "local_reason": "remote",
            "browser_name": None,
        }
    if sys.platform != "win32":
        return {
            "local_available": False,
            "local_reason": "当前服务不在 Windows 桌面环境，无法直接弹出本机浏览器。",
            "browser_name": None,
        }
    issue = browser_launch_issue()
    if issue:
        return {
            "local_available": False,
            "local_reason": issue,
            "browser_name": None,
        }
    exe, name = find_chromium_browser()
    if not exe:
        return {
            "local_available": False,
            "local_reason": "本机未找到 Microsoft Edge、Google Chrome 或 Brave 浏览器。",
            "browser_name": None,
        }
    return {
        "local_available": True,
        "local_reason": None,
        "browser_name": name,
    }


@dataclass
class PopupSession:
    id: str
    owner: str
    platform: str
    deadline: float
    status: str = "starting"
    message: str = "正在打开浏览器登录窗口…"
    browser_name: str | None = None
    credential: dict | None = None
    cancelled: threading.Event = field(default_factory=threading.Event, repr=False)
    finish_requested: threading.Event = field(default_factory=threading.Event, repr=False)
    wake: threading.Event = field(default_factory=threading.Event, repr=False)


class PlatformPopupManager:
    def __init__(
        self,
        *,
        browser_factory: Callable[[str, Path], PlainBrowserLoginSession] | None = None,
        poll_interval: float = 1.5,
        startup_grace: float = 4.0,
        ttl: int = 600,
    ):
        self.browser_factory = browser_factory
        self.poll_interval = poll_interval
        self.startup_grace = startup_grace
        self.ttl = ttl
        self._guard = threading.RLock()
        self._sessions: dict[str, PopupSession] = {}
        self._latest: dict[tuple[str, str], str] = {}

    @staticmethod
    def _payload(session: PopupSession) -> dict[str, object]:
        data: dict[str, object] = {
            "session_id": session.id,
            "platform": session.platform,
            "status": session.status,
            "message": session.message,
            "completed": session.status == "confirmed",
            "browser_name": session.browser_name,
            "expires_in": max(0, int(session.deadline - time.monotonic())),
        }
        if session.credential is not None:
            data["credential"] = dict(session.credential)
        return data

    def _prune(self) -> None:
        cutoff = time.monotonic() - 300
        for sid, session in list(self._sessions.items()):
            if session.status in TERMINAL_STATUSES and session.deadline < cutoff:
                self._sessions.pop(sid, None)

    def _get(self, session_id: str, owner: str, platform: str) -> PopupSession:
        session = self._sessions.get(session_id)
        if not session or session.owner != owner or session.platform != platform:
            raise HTTPException(404, "弹窗登录会话不存在。")
        return session

    def start(
        self,
        owner: str,
        platform: str,
        *,
        home: Path,
        validate: Callable[[], bool],
        save_captured: Callable[[str, Callable[[], bool]], dict],
    ) -> dict[str, object]:
        spec = platform_spec(platform)
        with self._guard:
            self._prune()
            latest_id = self._latest.get((owner, platform))
            latest = self._sessions.get(latest_id) if latest_id else None
            if latest and latest.status not in TERMINAL_STATUSES:
                return self._payload(latest)
            if any(
                s.owner == owner and s.status not in TERMINAL_STATUSES
                for s in self._sessions.values()
            ):
                raise HTTPException(409, "当前已有正在进行的弹窗登录，请先完成或取消。")
            if sum(s.status not in TERMINAL_STATUSES for s in self._sessions.values()) >= 2:
                raise HTTPException(409, "本机已有多个登录窗口打开，请完成后再试。")

            session = PopupSession(
                id=uuid4().hex,
                owner=owner,
                platform=platform,
                deadline=time.monotonic() + self.ttl,
                message=f"正在打开 {spec.name} 登录窗口…",
            )
            self._sessions[session.id] = session
            self._latest[(owner, platform)] = session.id

        threading.Thread(
            target=self._run,
            args=(session, home, validate, save_captured),
            daemon=True,
            name=f"platform-popup-{platform}",
        ).start()
        return self._payload(session)

    def status(self, session_id: str, owner: str, platform: str) -> dict[str, object]:
        with self._guard:
            return self._payload(self._get(session_id, owner, platform))

    def finish(self, session_id: str, owner: str, platform: str) -> dict[str, object]:
        with self._guard:
            session = self._get(session_id, owner, platform)
            if session.status in {"starting", "waiting_login"}:
                session.finish_requested.set()
                session.wake.set()
                session.message = "正在关闭浏览器并读取登录凭据…"
            return self._payload(session)

    def cancel(self, session_id: str, owner: str, platform: str) -> dict[str, object]:
        with self._guard:
            session = self._get(session_id, owner, platform)
            if session.status not in TERMINAL_STATUSES:
                session.cancelled.set()
                session.wake.set()
                session.status = "cancelled"
                session.message = "已取消弹窗登录，正在关闭窗口并清理临时目录。"
            return self._payload(session)

    def cancel_for_owner(self, owner: str, platform: str | None = None) -> None:
        with self._guard:
            for session in self._sessions.values():
                if session.owner != owner:
                    continue
                if platform is not None and session.platform != platform:
                    continue
                if session.status not in TERMINAL_STATUSES:
                    session.cancelled.set()
                    session.wake.set()
                    session.status = "cancelled"
                    session.message = "授权状态已变更，弹窗登录已取消。"

    def _make_browser(self, platform: str, home: Path) -> PlainBrowserLoginSession:
        if self.browser_factory is not None:
            return self.browser_factory(platform, home)
        return PlainBrowserLoginSession(platform, home)

    def _run(
        self,
        session: PopupSession,
        home: Path,
        validate: Callable[[], bool],
        save_captured: Callable[[str, Callable[[], bool]], dict],
    ) -> None:
        spec = platform_spec(session.platform)
        browser: PlainBrowserLoginSession | None = None
        final_status = "failed"
        final_message = f"{spec.name} 弹窗登录未完成，请重试。"
        final_credential: dict | None = None
        try:
            if session.cancelled.is_set() or not validate():
                final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                return

            browser = self._make_browser(session.platform, home)
            browser_name = browser.open_plain(session.cancelled)
            opened_at = time.monotonic()
            with self._guard:
                if session.cancelled.is_set():
                    final_status, final_message = "cancelled", "已取消弹窗登录。"
                    return
                session.browser_name = browser_name
                session.status = "waiting_login"
                session.message = (
                    f"已在 {browser_name} 窗口打开 {spec.name}。请完成登录看到头像后关闭该窗口，"
                    "或直接点击下方「我已登录，读取授权」。"
                )

            ready_to_read = False
            while time.monotonic() < session.deadline:
                if session.cancelled.is_set() or not validate():
                    final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                    return
                if session.finish_requested.is_set():
                    ready_to_read = True
                    break
                if time.monotonic() - opened_at >= self.startup_grace and not browser.is_plain_open():
                    ready_to_read = True
                    break
                remaining = max(0.05, session.deadline - time.monotonic())
                session.wake.wait(min(self.poll_interval, remaining))
                session.wake.clear()

            if not ready_to_read:
                final_status, final_message = "expired", "弹窗登录已超时，请重新点击弹窗登录。"
                return

            with self._guard:
                if session.cancelled.is_set() or not validate():
                    final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                    return
                session.status = "reading"
                session.message = f"正在关闭 {browser_name} 并通过后台安全读取 {spec.name} 登录凭据…"

            raw_cookies = browser.read_cookies_after_close(session.cancelled)
            browser.close()
            browser = None

            filtered = filter_platform_cookies(raw_cookies, session.platform)
            if not has_platform_login_cookie(filtered, session.platform):
                final_status = "failed"
                final_message = (
                    f"未检测到 {spec.name} 的已登录凭据：请确认在弹出窗口中完成登录、"
                    "看到账号头像或首页后再关闭窗口。"
                )
                return

            netscape_text = cdp_cookies_to_netscape(filtered, session.platform)
            with self._guard:
                if session.cancelled.is_set() or not validate():
                    final_status, final_message = "cancelled", "登录已取消或网站账号已退出。"
                    return
                session.status = "verifying"
                session.message = f"已读取凭据，正在向 {spec.name} 核验登录是否有效…"

            metadata = save_captured(netscape_text, lambda: not session.cancelled.is_set() and validate())
            final_credential = metadata
            final_status = "confirmed"
            if metadata.get("sync_pending"):
                final_message = f"{spec.name} 验证通过并已加密保存，评论服务待重试同步。"
            else:
                final_message = f"{spec.name} 弹窗登录成功，授权已验证并加密保存。"
        except PlainBrowserCancelled:
            final_status, final_message = "cancelled", "已取消弹窗登录。"
        except (PlainBrowserEnvironmentError, PlainBrowserError) as exc:
            final_status, final_message = "failed", str(exc) or final_message
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else final_message
            final_status = "cancelled" if exc.status_code == 401 else "failed"
            final_message = detail
        except Exception:
            final_status, final_message = "failed", f"{spec.name} 弹窗登录发生异常，请重试。"
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            with self._guard:
                if session.cancelled.is_set() and final_status != "confirmed":
                    final_status = "cancelled"
                    final_message = "已取消弹窗登录。"
                session.status = final_status
                session.message = final_message
                if final_credential is not None:
                    session.credential = final_credential


popup_login_manager = PlatformPopupManager()
