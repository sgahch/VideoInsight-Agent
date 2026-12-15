"""A short-lived, job-local view of the *existing* Douyin verification tab.

Only the private worker and its parent share this socket. No remote debugging
port, stored images, keyboard input, navigation or automated solver.
"""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
import threading
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

WAITING = "请在评论中心的抖音验证画面中手动验证，最多等待 3 分钟。"
STOPPED = "抖音人机验证未完成，授权和已有评论已保留。可再次点击「验证并继续」。"
REQUIRED = "抖音要求人机验证，授权和已有评论已保留。请在评论中心点击「验证并继续」。"
MAX_IMAGE = 1_500_000
MAX_COMMAND = 8192
MAX_HOLD_IDLE = 10
LEGACY_BROWSER_ERRORS = ("抓取未完成（Error）", "抓取未完成（TimeoutError）")
PAGE_FAILED = "抖音页面未就绪"


def saved_count(total: int) -> str:
    return f"已保存 {total} 条评论。" if total else "还没有抓到评论。"


def needs_work_page(job: dict) -> bool:
    return (job.get("message") or "").startswith((
        *LEGACY_BROWSER_ERRORS, PAGE_FAILED,
        "抖音评论接口未返回可用分页（DataFetchError）", "抖音评论响应为空",
        "抖音评论请求返回网页", "抖音评论响应格式异常", "抖音作品页加载失败",
    ))


def eligible(job: dict) -> bool:
    return (job.get("platform") == "dy" and job.get("source") != "local-browser"
            and job.get("status") in {"blocked", "partial"}
            and (needs_work_page(job) or (job.get("message") or "").startswith(
                ("抖音要求人机验证", "抖音人机验证未完成", "抖音人机验证窗口"))))


def challenge(title):
    return any(word in title for word in ("验证码", "安全验证", "人机验证"))


def allowed(url):
    try:
        uri = urlsplit(url)
        return (uri.scheme == "https" and uri.hostname in {"www.douyin.com", "douyin.com"}
                and uri.port in (None, 443) and not uri.username and not uri.password)
    except ValueError:
        return False


class Pointer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["down", "move", "up"]
    x: float = Field(ge=0, le=1, allow_inf_nan=False)
    y: float = Field(ge=0, le=1, allow_inf_nan=False)


class ViewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    frame: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    events: list[Pointer] = Field(default_factory=list, max_length=32)


class Channel:
    """One request in flight. Drop a broken stream instead of mixing replies."""
    def __init__(self, sock):
        self.sock = sock
        sock.settimeout(5)
        self.lock = threading.Lock()

    def call(self, command):
        data = json.dumps(command, separators=(",", ":")).encode() + b"\n"
        if len(data) > MAX_COMMAND or not self.lock.acquire(blocking=False):
            return {"busy": True}
        try:
            self.sock.sendall(data)
            result = bytearray()
            while len(result) <= MAX_IMAGE + 512:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                result.extend(chunk)
                if result.endswith(b"\n"):
                    return json.loads(result)
            raise ConnectionError()
        except (OSError, ValueError):
            self.sock.close()
            return {"ended": True}
        finally:
            self.lock.release()


class View:
    def __init__(self, page):
        self.page = page
        self.token = None
        self.key = None
        self.pressed = False
        self.generation = 0
        self.last_input = self.last_frame = 0.0

    def navigated(self, frame):
        # A challenge may be replaced inside a child frame without changing
        # the parent URL. Invalidate input on either type of navigation.
        self.generation += 1
        self.token = self.key = None

    async def geometry(self):
        generation = self.generation
        url, title, width, height = await self.page.evaluate(
            "() => [location.href, document.title, innerWidth, innerHeight]")
        if (generation == self.generation and allowed(url) and url == self.page.url
                and challenge(title) and 1 <= width <= 1920 and 1 <= height <= 1440):
            return generation, url, width, height

    async def handle(self, command):
        req = ViewRequest.model_validate(command)
        key = await self.geometry()
        if not key:
            return {"ended": True}
        now = asyncio.get_running_loop().time()
        if self.key != key or now - self.last_frame > 5:
            self.token, self.key = secrets.token_hex(16), key
        if req.events and req.frame != self.token:
            return {"reset": True}
        for point in req.events:
            if (point.kind == "down") == self.pressed or await self.geometry() != key:
                return {"reset": True}
            self.last_input = asyncio.get_running_loop().time()
            await self.page.mouse.move(point.x * (key[2] - 1), point.y * (key[3] - 1))
            if point.kind in ("up", "down"):
                if await self.geometry() != key:
                    return {"ended": True}
                if point.kind == "down":
                    await self.page.mouse.down()
                else:
                    await self.page.mouse.up()
                self.pressed = point.kind == "down"
        if await self.geometry() != key:
            return {"ended": True}
        jpeg = await self.page.screenshot(type="jpeg", quality=74, timeout=2500, full_page=False)
        if not jpeg or len(jpeg) > MAX_IMAGE * 3 // 4 or await self.geometry() != key:
            return {"reset": True}
        self.last_frame = asyncio.get_running_loop().time()
        return {"image": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
                "frame": self.token}


async def serve(sock, page, store, job_id, timeout=180):
    """Return to the same worker only when the platform leaves its challenge."""
    try:
        return await asyncio.wait_for(_serve(sock, page, store, job_id, timeout), timeout)
    except asyncio.TimeoutError:
        return False


async def _serve(sock, page, store, job_id, timeout):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    sock.setblocking(False)
    buf = bytearray()
    view = View(page)
    page.on("framenavigated", view.navigated)
    try:
        if not allowed(page.url):
            return False
        if not store.status(job_id, "running", WAITING, expected=("running",)):
            raise asyncio.CancelledError()
        while (left := deadline - loop.time()) > 0:
            if store.job(job_id)["status"] != "running":
                raise asyncio.CancelledError()
            if not allowed(page.url):
                return False
            if view.pressed and (not view.token or loop.time() - view.last_input >= MAX_HOLD_IDLE):
                return False
            if not challenge(await page.title()):
                # A navigation may briefly have an empty title.
                await asyncio.sleep(.25)
                if allowed(page.url) and await page.title() and not challenge(await page.title()):
                    return True
                continue
            try:
                data = await asyncio.wait_for(loop.sock_recv(sock, MAX_COMMAND), min(.45, left))
            except asyncio.TimeoutError:
                continue
            if not data or loop.time() >= deadline:
                return False
            if store.job(job_id)["status"] != "running":
                raise asyncio.CancelledError()
            buf.extend(data)
            if len(buf) > MAX_COMMAND:
                return False
            if not buf.endswith(b"\n"):
                continue
            cmd = json.loads(buf)
            buf.clear()
            try:
                result = await asyncio.wait_for(view.handle(cmd), 3.5)
            except Exception:
                # A navigation during capture must not disclose its destination.
                result = {"reset": True}
            interrupted = view.pressed and not result.get("image")
            if interrupted:
                result = {"ended": True}
            await asyncio.wait_for(loop.sock_sendall(sock, json.dumps(result).encode() + b"\n"), 2)
            if interrupted:
                return False
        return False
    except Exception:
        return False
    finally:
        page.remove_listener("framenavigated", view.navigated)
        store.status(job_id, "running", "正在确认抖音验证结果。", expected=("running",))
