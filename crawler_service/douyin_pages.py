"""Read the selected work's own comment pages in the authorized Douyin tab."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

from crawler_service.credentials import LoginExpired
from crawler_service.manual_verification import allowed, challenge

DENIED = "抖音拒绝了评论请求，已停止采集。请在抖音确认该作品的评论是否可见。"
LIMITED = "抖音限制了请求频率，已停止采集。请稍后再试。"
VERIFY = "抖音要求人机验证，请在评论中心完成验证后继续。"
EMPTY = "抖音评论响应为空，未确认分页。"
WEB = "抖音评论请求返回网页，未确认分页。"
INVALID = "抖音评论响应格式异常，未确认分页。"


class PlatformVerificationRequired(Exception):
    """The user must complete verification in the collection tab."""


class PageIssue(ValueError):
    """Only fixed messages may cross the worker boundary."""


def fetch_issue(exc):
    # MediaCrawler appends the entire response to the exception. Never log it.
    text = str(exc).lower().strip()
    if text == "account blocked,":
        return PageIssue(EMPTY)
    if text in {"blocked", "account blocked", "account blocked, blocked"}:
        return PageIssue(DENIED)
    if challenge(text) or "captcha" in text:
        return PageIssue(VERIFY)
    if "<html" in text or "<!doctype" in text:
        return PageIssue(WEB)
    return PageIssue(INVALID)


def response_key(url, video):
    """Accept only the exact work, stream and requested cursor. No URL replay."""
    # The web player also serves comments from this exact sibling host.
    # This allowlist never grants navigation or verification access.
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in
                {"www.douyin.com", "douyin.com", "www-hj.douyin.com"}
                or parts.port not in (None, 443) or "@" in parts.netloc):
            return None
    except ValueError:
        return None
    root = "/aweme/v1/web/comment/list/"
    if parts.path not in (root, root + "reply/"):
        return None
    query = parse_qs(parts.query, keep_blank_values=True)
    reply = parts.path != root
    if query.get("item_id" if reply else "aweme_id") != [video]:
        return None
    cursor = query.get("cursor")
    if not cursor or len(cursor) != 1 or not re.fullmatch(r"[0-9]{1,20}", cursor[0]):
        return None
    parent = query.get("comment_id", [])
    if reply and (len(parent) != 1 or not re.fullmatch(r"[0-9]{1,30}", parent[0])):
        return None
    return (parent[0] if reply else "", int(cursor[0]))


def check_status(status):
    if status == 401:
        raise LoginExpired()
    if status == 429:
        raise PageIssue(LIMITED)
    if status in (403, 451):
        raise PageIssue(DENIED)
    if status >= 400:
        raise PageIssue("抖音作品或评论暂时无法访问。")


class WorkPage:
    """Observe normal page loads. The existing pager owns writes and checkpoints."""

    def __init__(self, client, video, verify):
        if not re.fullmatch(r"[0-9]{1,30}", video):
            raise PageIssue("抖音作品编号无效。")
        self.client, self.video, self.verify = client, video, verify
        self.page = client.playwright_page
        self.responses = {}
        self.positions = {}
        self.first = asyncio.Event()

    def capture(self, response):
        if getattr(getattr(response, "request", None), "method", "GET") != "GET":
            return
        key = response_key(response.url, self.video)
        if key is not None and len(self.responses) < 64:
            self.responses.setdefault(key, response)
            if key == ("", 0):
                self.first.set()

    async def check_page(self):
        if not allowed(self.page.url):
            raise PageIssue("抖音作品跳转到了其他站点，已停止采集。")
        await self.verify()
        path = urlsplit(self.page.url).path.rstrip("/")
        if not allowed(self.page.url) or path not in {
            f"/{kind}/{self.video}" for kind in ("video", "note", "slides")
        }:
            raise PageIssue("抖音未打开指定作品，已停止采集。请检查原链接和访问权限。")

    async def __aenter__(self):
        self.page.on("response", self.capture)
        try:
            try:
                response = await self.page.goto("https://www.douyin.com/video/" + self.video,
                                                wait_until="domcontentloaded", timeout=35000)
            except Exception as exc:
                if type(exc).__name__ == "TimeoutError":
                    raise PageIssue("抖音作品页加载失败，等待页面就绪超时。") from None
                raise PageIssue("抖音作品页加载失败，请稍后再试。") from None
            if response is not None:
                check_status(response.status)
            await self.check_page()
            if not self.first.is_set():
                try:
                    await asyncio.wait_for(self.first.wait(), 3)
                except asyncio.TimeoutError:
                    await self.check_page()
                    # On desktop the comments may be below the player, without a tab.
                    section = self.page.locator('[data-e2e="comment-list"]').first
                    if await section.is_visible():
                        await section.scroll_into_view_if_needed(timeout=3000)
                    tab = self.page.get_by_role("tab", name=re.compile(r"^评论(?:\s*[\d.万亿+()（）]+)?$")).first
                    if await tab.is_visible() and await tab.get_attribute("aria-selected") != "true":
                        try:
                            await tab.click(timeout=2000)
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(self.first.wait(), 12)
                    except asyncio.TimeoutError:
                        pass
            await self.check_page()
            await self.client.update_cookies(browser_context=self.page.context)
            return self
        except BaseException:
            self.detach()
            raise

    def detach(self):
        self.page.remove_listener("response", self.capture)
        self.responses.clear()

    async def __aexit__(self, *args):
        self.detach()

    async def get_aweme_comments(self, video, cursor):
        return await self.read(("", cursor), self.client.get_aweme_comments, video, cursor)

    async def get_sub_comments(self, video, root, cursor):
        return await self.read((root, cursor), self.client.get_sub_comments, video, root, cursor)

    @property
    def visible_listing(self):
        # Only a scrollable DOM client can advance the root feed independently.
        # Response-only clients retain the per-page reply checkpoint contract.
        return self.first.is_set() and callable(getattr(self.page, "locator", None))

    async def check_login_dialog(self):
        # An explicit login prompt is not evidence that saved credentials
        # expired. Leave them untouched and do not request behind the dialog.
        text = getattr(self.page, "get_by_text", None)
        if (text and await text("扫码登录", exact=True).first.is_visible()
                and await text("密码登录", exact=True).first.is_visible()):
            raise PageIssue("抖音评论响应为空，作品页显示登录窗口。请在「平台授权」重新验证抖音登录后继续。")

    async def expand_replies(self, key):
        # Only use the normal expand button, never a synthetic request.
        # A returned page is still keyed by both work ID and thread ID.
        await self.check_page()
        await self.check_login_dialog()
        index = self.positions.get(key[0])
        if index is None or not hasattr(self.page, "locator"):
            return
        rows = self.page.locator('[data-e2e="comment-list"] > div > [data-e2e="comment-item"]')
        row = rows.nth(index)
        button = row.get_by_role("button", name=re.compile(r"^(?:展开|查看更多|更多).*回复"))
        if await button.count() != 1:
            return
        try:
            await button.evaluate("el => el.scrollIntoView({block:'center'})", timeout=2500)
            await button.click(timeout=4000)
        except Exception:
            await self.check_page()
            raise PageIssue("抖音作品页加载失败，回复按钮不可用。") from None
        for _ in range(28):
            if key in self.responses:
                break
            await asyncio.sleep(.25)
        await self.check_page()

    async def request_next(self, key):
        # Let the visible list load its next page. Consume only the exact
        # work and cursor. Never replay a captured URL or a refused request.
        await self.check_page()
        await self.check_login_dialog()
        item = self.page.locator('[data-e2e="comment-list"] [data-e2e="comment-item"]').last
        if not await item.is_visible():
            return
        try:
            await item.evaluate("el => el.scrollIntoView({block:'center'})", timeout=2500)
        except Exception:
            await self.check_page()
            return
        for _ in range(24):
            if key in self.responses:
                break
            await asyncio.sleep(.25)
        await self.check_page()

    async def read(self, key, method, *args):
        if args[0] != self.video:
            raise PageIssue("评论与目标作品不匹配，已停止采集。")
        if (not key[0] and key[1] and self.first.is_set() and key not in self.responses
                and hasattr(self.page, "locator")):
            await self.request_next(key)
        if key[0] and self.first.is_set() and key not in self.responses:
            await self.expand_replies(key)
        response = self.responses.pop(key, None)
        if response is not None:
            check_status(response.status)
            try:
                data = await asyncio.wait_for(response.json(), 8)
            except Exception:
                try:
                    body = await asyncio.wait_for(response.text(), 2)
                except Exception:
                    body = None
                if body is None:
                    raise PageIssue(INVALID) from None
                if not body.strip():
                    await self.check_page()
                    await self.check_login_dialog()
                    raise PageIssue(EMPTY + " 作品页返回了空白内容。") from None
                raise fetch_issue(body) from None
        else:
            # Use the regular client only for a page not present in the tab.
            # Never retry a refusal or send captured requests a second time.
            await self.check_page()
            await self.check_login_dialog()
            try:
                data = await asyncio.wait_for(method(*args), 25)
            except asyncio.TimeoutError:
                raise PageIssue("抖音作品页加载失败，等待评论分页超时。") from None
            except Exception as exc:
                if type(exc).__name__ != "DataFetchError":
                    raise
                issue = fetch_issue(exc)
                if str(issue) == EMPTY:
                    await self.check_page()
                    await self.check_login_dialog()
                    raise PageIssue(EMPTY + " 作品页未加载目标分页，接口也没有返回内容。") from None
                raise issue from None
        if not isinstance(data, dict):
            raise PageIssue(INVALID)
        for item in data.get("comments") or []:
            if isinstance(item, dict) and key[0] and item.get("reply_id") is not None:
                if str(item["reply_id"]) != str(key[0]):
                    raise PageIssue("评论回复与目标评论不匹配，已停止采集。")
            if not key[0] and isinstance(item, dict) and item.get("cid"):
                self.positions.setdefault(str(item["cid"]), len(self.positions))
            if isinstance(item, dict) and item.get("aweme_id") is not None and str(item["aweme_id"]) != self.video:
                raise PageIssue("评论与目标作品不匹配，已停止采集。")
        return data
