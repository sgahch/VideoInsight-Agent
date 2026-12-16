from __future__ import annotations

import asyncio
import importlib
import logging
import os
import socket
import sqlite3
import sys
from copy import copy
from functools import partial

from app.cookies import netscape_cookie_header, netscape_cookie_objects, platform_cookie_host
from crawler_service import manual_verification as mv
from crawler_service.pagination import Pager
from crawler_service.douyin_pages import PageIssue, WorkPage, PlatformVerificationRequired
from crawler_service.runtime import browser_options, runtime_status, state_dir as runtime_state_dir, upstream_dir
from crawler_service.store import PLATFORMS, Store
from crawler_service.cookie_storage import cookie_path
from crawler_service.engines import ENGINES, WORKER_STATES
from crawler_service.credentials import CredentialStore, CredentialError, LoginExpired, service_owner


COOKIE_ORIGINS = {
    "dy": "https://www.douyin.com/",
    "ks": "https://www.kuaishou.com/",
    "bili": "https://api.bilibili.com/",
}


class PlatformAuthorizationUnconfirmed(Exception):
    pass


def capture_failure(exc: BaseException, platform: str, total: int) -> str:
    """Never forward browser logs, URLs or cookie values to the UI."""
    detail = str(exc)
    kind = type(exc).__name__
    saved = mv.saved_count(total)
    if "BrowserType.launch" in detail:
        return f"采集浏览器启动失败（{kind}），请检查浏览器运行环境。{saved}"
    if "BrowserContext.add_cookies" in detail:
        return f"平台授权载入失败（{kind}），请检查平台 Cookies 格式。{saved}"
    if platform == "dy" and kind in {"Error", "TimeoutError", "TargetClosedError"}:
        reason = "采集浏览器中断"
        for marker, description in (
            ("ERR_CONNECTION_RESET", "连接被重置"), ("ERR_NAME_NOT_RESOLVED", "域名解析失败"),
            ("ERR_CERT_", "证书验证失败"), ("ERR_CONNECTION_TIMED_OUT", "连接超时"),
            ("Execution context was destroyed", "页面跳转中断了读取"),
            ("ERR_ABORTED", "页面加载中断"), ("Page.goto", "首页加载失败"),
            ("Page.title", "读取页面标题失败"), ("Page.evaluate", "读取页面信息失败"),
        ):
            if marker in detail:
                reason = description
                break
        return f"{mv.PAGE_FAILED}（{reason}，{kind}）。{saved}可稍后重试。"
    return f"评论采集中断（{kind}）。{saved}请稍后重试。"


async def wait_for_douyin_verification(client, store, job_id, *, interactive, page=None, verification=None):
    if page is None:
        page = getattr(client, "playwright_page", None)
    if page is None:
        return False
    try:
        title = await asyncio.wait_for(page.title(), 6)
    except asyncio.TimeoutError:
        raise PageIssue(mv.PAGE_FAILED + "，读取页面标题超时。") from None
    if not mv.challenge(title):
        return False
    if verification is not None:
        if await mv.serve(verification, page, store, job_id):
            store.status(job_id, "running", "抖音验证页已关闭，正在继续原任务。", expected=WORKER_STATES)
            return True
        raise PlatformVerificationRequired()
    if not interactive:
        raise PlatformVerificationRequired()
    await page.bring_to_front()
    store.status(job_id, "running", "抖音要求人机验证，请在弹出的抓取浏览器中手动完成验证；授权已保留，最多等待 3 分钟。", expected=WORKER_STATES)
    deadline = asyncio.get_running_loop().time() + 180
    while mv.challenge(await page.title()):
        if asyncio.get_running_loop().time() >= deadline:
            raise PlatformVerificationRequired()
        current = store.job(job_id)
        if current["status"] not in WORKER_STATES:
            raise asyncio.CancelledError()
        await asyncio.sleep(1)
    return True


async def check_douyin_account_page(browser_context, store, job_id, *, interactive, verification=None):
    """Wait for Douyin's own account page to finish restoring the saved session."""
    page = await browser_context.new_page()
    try:
        try:
            response = await page.goto(
                "https://www.douyin.com/user/self", wait_until="domcontentloaded", timeout=15000,
            )
        except Exception:
            return False
        if response is not None and response.status == 401:
            raise LoginExpired()
        await wait_for_douyin_verification(None, store, job_id, interactive=interactive, page=page, verification=verification)
        try:
            await page.wait_for_function("localStorage.getItem('HasUserLogin') === '1'", timeout=6000)
        except Exception:
            if not await wait_for_douyin_verification(
                None, store, job_id, interactive=interactive, page=page, verification=verification
            ):
                return False
            try:
                await page.wait_for_function("localStorage.getItem('HasUserLogin') === '1'", timeout=6000)
            except Exception:
                return False
        return True
    finally:
        await page.close()


async def run_work_tab(crawler, playwright, *, headless):
    """Remote continuation owns one tab, from opening the work to the final page."""
    context = await crawler.launch_browser(playwright.chromium, None, user_agent=None, headless=headless)
    crawler.browser_context = context
    try:
        # The launch hook has restored the account's existing managed session.
        # WorkPage attaches its response listener before the first navigation.
        crawler.context_page = await context.new_page()
        crawler.dy_client = await crawler.create_douyin_client(None)
        await crawler.get_specified_awemes()
    finally:
        await context.close()
        crawler.browser_context = None


def bind_douyin_work(crawler, target_url, collect):
    """A validated work ID is enough. Video metadata is not a comment dependency."""
    from app.media_urls import _canonical_shape
    from urllib.parse import urlsplit
    # Extract only the numeric ID here. The original URL is never navigated.
    canonical, short = _canonical_shape(target_url)
    path = urlsplit(canonical).path
    video = path.rsplit("/", 1)[-1]
    if short or not path.startswith("/video/") or not video.isdecimal():
        raise ValueError("未解析到抖音作品编号")

    async def collect_work():
        return await collect(crawler.dy_client, video)

    crawler.get_specified_awemes = collect_work


async def run(job_id: str, *, interactive: bool = False, verification=None):
    state_dir = runtime_state_dir()
    store = Store(state_dir / "comments.db")
    job = store.job(job_id)
    if not job or job.get("source") == "local-browser" or job["status"] not in WORKER_STATES:
        return
    platform = job["platform"]
    if job["engine"] not in ENGINES or (platform != "bili" and job["engine"] != "mediacrawler"):
        store.status(job_id, "blocked", "任务保存的评论引擎无效，已停止；请检查配置和任务记录。", expected=WORKER_STATES)
        return
    platform_name = PLATFORMS[platform]
    login_message = ("小红书登录 Cookies 尚未配置，请联系管理员后继续。" if platform == "xhs" else
                     f"{platform_name}授权缺失、过期或不可用，请前往“平台 Cookies 授权”完成授权后继续。")
    cookies, cookie_entries, credential_revision, managed = "", None, None, False
    try:
        owner = service_owner(job["owner"])
        credentials = CredentialStore(state_dir / "comments.db") if platform in COOKIE_ORIGINS else None
        if credentials and credentials.public(owner, platform)["stored"]:
            saved = credentials.load(owner, platform)
            if saved:
                cookies, credential_revision, managed = saved["content"], saved["revision"], saved["managed"]
                if managed:
                    if job["engine"] == "mediacrawler":
                        cookie_entries = [entry for entry in netscape_cookie_objects(cookies)
                                          if platform_cookie_host(entry["domain"], platform)]
                    cookies = netscape_cookie_header(cookies, COOKIE_ORIGINS[platform])
        else:
            authorization = cookie_path(state_dir, platform, owner)
            if authorization.exists():
                cookies = authorization.read_text(encoding="utf-8").strip()
    except (CredentialError, ValueError):
        store.status(job_id, "needs_login", login_message, expected=WORKER_STATES)
        return
    except (OSError, sqlite3.Error):
        store.status(job_id, "blocked", "暂时无法读取平台授权，评论采集已停止。请稍后重试。", expected=WORKER_STATES)
        return
    if not cookies and not cookie_entries:
        store.status(job_id, "needs_login", login_message, expected=WORKER_STATES)
        return
    # Dispatch by the persisted job, never today's environment switch.
    if platform == "bili" and job["engine"] == "bilibili_api":
        from crawler_service.bilibili_collector import run as run_bilibili
        await run_bilibili(store, job, cookies)
        return
    pager = Pager(store, job_id, platform)
    crawler = None
    client_class, original_pong, original_short_resolver = None, None, None
    original_dir = os.getcwd()
    try:
        status = runtime_status()
        if not all(status[key] for key in ("source_installed", "playwright_installed", "node_installed")):
            store.status(job_id, "blocked", "MediaCrawler 运行环境尚未安装完整，请运行 python -m crawler_service.manage install。", expected=WORKER_STATES)
            return
        target_url = job["url"]
        if platform == "dy":
            import httpx
            from app.media_urls import canonical_media_url, media_hostname, resolve_local_douyin_short_url
            from app.url_safety import UnsafeURL

            if media_hostname(target_url) == "v.douyin.com":
                try:
                    if service_owner(job["owner"]):
                        target_url = canonical_media_url(target_url, resolve_short=True)
                    else:
                        target_url = resolve_local_douyin_short_url(target_url)
                except (UnsafeURL, httpx.HTTPError):
                    store.status(job_id, "partial" if job["total"] else "blocked",
                                 "抖音短链暂未解析到具体作品，未开始读取评论。已保留授权。", expected=WORKER_STATES)
                    return
        os.chdir(upstream_dir())
        sys.path.insert(0, os.getcwd())
        import config
        config.PLATFORM = platform
        config.HEADLESS = platform != "dy" or sys.platform != "win32" or (managed and not interactive)
        config.ENABLE_CDP_MODE = False
        config.SAVE_LOGIN_STATE = False
        config.LOGIN_TYPE = "cookie"
        config.COOKIES = cookies
        config.CRAWLER_TYPE = "detail"
        config.SAVE_DATA_OPTION = "jsonl"
        config.SAVE_DATA_PATH = str(state_dir / "upstream")
        config.ENABLE_GET_COMMENTS = True
        config.ENABLE_GET_SUB_COMMENTS = True
        config.ENABLE_GET_MEDIA = False
        config.ENABLE_GET_WORDCLOUD = False
        config.MAX_CONCURRENCY_NUM = 1
        config.CRAWLER_MAX_SLEEP_SEC = 2
        config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = sys.maxsize
        config.CRAWLER_MAX_NOTES_COUNT = 1
        config.USER_DATA_DIR = str(state_dir / "profiles" / "%s")
        setattr(config, {"dy": "DY_SPECIFIED_ID_LIST", "ks": "KS_SPECIFIED_ID_LIST", "bili": "BILI_SPECIFIED_ID_LIST", "xhs": "XHS_SPECIFIED_NOTE_URL_LIST"}[platform], [target_url])
        # Upstream may include request details in error logs.
        log_level = logging.CRITICAL + 1 if managed else logging.ERROR
        logging.getLogger("MediaCrawler").setLevel(log_level)
        module_name, class_name, client_name, method_name = {
            "dy": ("douyin", "DouYinCrawler", "DouYinClient", "get_aweme_all_comments"),
            "ks": ("kuaishou", "KuaishouCrawler", "KuaiShouClient", "get_video_all_comments"),
            "bili": ("bilibili", "BilibiliCrawler", "BilibiliClient", "get_video_all_comments"),
            "xhs": ("xhs", "XiaoHongShuCrawler", "XiaoHongShuClient", "get_note_all_comments"),
        }[platform]
        core = importlib.import_module(f"media_platform.{module_name}.core")
        logging.getLogger("MediaCrawler").setLevel(log_level)
        client_module = importlib.import_module(f"media_platform.{module_name}.client")
        client_class = getattr(client_module, client_name)
        login_expired = False
        verification_required = False
        if platform == "dy" and credential_revision is not None:
            original_pong = client_class.pong
            async def authenticated_pong(client, *args, **kwargs):
                if managed:
                    client.cookie_urls = [COOKIE_ORIGINS[platform]]
                interactive = not config.HEADLESS
                refresh_session = await wait_for_douyin_verification(client, store, job_id, interactive=interactive, verification=verification)
                authenticated = await original_pong(client, *args, **kwargs)
                context = kwargs.get("browser_context") or (args[0] if args else None)
                if not authenticated and context is not None:
                    authenticated = await check_douyin_account_page(context, store, job_id, interactive=interactive, verification=verification)
                    refresh_session = refresh_session or authenticated or verification is not None
                if refresh_session and context is not None:
                    await client.update_cookies(browser_context=context)
                if not authenticated:
                    store.status(job_id, "running", "抖音账号页暂未确认登录，正在请求评论。已保留授权。", expected=WORKER_STATES)
                # Credentials are already loaded. Let the platform accept or reject
                # this request; upstream's fallback would re-import the same Cookies.
                return True
            client_class.pong = authenticated_pong
        elif managed:
            original_pong = client_class.pong

            async def verify_loaded_session(client, *args, **kwargs):
                client.cookie_urls = [COOKIE_ORIGINS[platform]]
                if not await original_pong(client, *args, **kwargs):
                    # Upstream's Cookie login fallback would replace domain and path.
                    raise PlatformAuthorizationUnconfirmed()
                return True

            client_class.pong = verify_loaded_session
        if managed and platform == "ks":
            original_short_resolver = client_class.resolve_short_url

            async def resolve_public_short_url(client, url):
                resolver = copy(client)
                resolver.headers = {name: value for name, value in client.headers.items() if name.lower() != "cookie"}
                return await original_short_resolver(resolver, url)

            client_class.resolve_short_url = resolve_public_short_url

        async def collect(client, *args, **kwargs):
            nonlocal login_expired, verification_required
            video_id = args[0] if args else kwargs.get("aweme_id") or kwargs.get("photo_id") or kwargs.get("video_id") or kwargs.get("note_id")
            token = (args[1] if len(args) > 1 else kwargs.get("xsec_token", "")) if platform == "xhs" else ""
            try:
                if platform == "dy" and getattr(client, "playwright_page", None) is not None:
                    async def check_verification():
                        if await wait_for_douyin_verification(
                            client, store, job_id, interactive=not config.HEADLESS, verification=verification
                        ):
                            await client.update_cookies(browser_context=client.playwright_page.context)

                    store.status(job_id, "running", "正在原采集窗口打开抖音作品，读取评论分页。", expected=WORKER_STATES)
                    async with WorkPage(client, str(video_id), check_verification) as work:
                        return await pager.run(work, str(video_id), token)
                return await pager.run(client, str(video_id), token)
            except PlatformVerificationRequired:
                verification_required = True
                return []
            except PageIssue as exc:
                pager.issues.insert(0, f"{exc} 授权和已有评论已保留。")
                return []
            except LoginExpired:
                # Upstream waits on child tasks without re-raising their exceptions.
                login_expired = True
                return []
            except Exception as exc:
                # The upstream core may catch errors; retain the fact independently.
                if platform == "dy":
                    pager.issues.append(f"抖音评论接口未返回可用分页（{type(exc).__name__}）。授权已保留。")
                else:
                    pager.issues.append(f"评论分页未完成（{type(exc).__name__}），请检查平台登录或验证状态后继续。")
                return []

        setattr(client_class, method_name, collect)
        crawler = getattr(core, class_name)()
        if managed:
            crawler.cookie_urls = [COOKIE_ORIGINS[platform]]
        original_launch = crawler.launch_browser

        class ConfiguredChromium:
            """Use bundled Chromium or an explicitly selected local browser."""
            def __init__(self, browser_type):
                self.browser_type = browser_type

            def __getattr__(self, name):
                return getattr(self.browser_type, name)

            async def launch(self, **options):
                options.pop("channel", None)
                args = list(options.get("args") or [])
                options.update(browser_options())
                flag = "--disable-blink-features=AutomationControlled"
                if flag not in args:
                    args.append(flag)
                options["args"] = args
                return await self.browser_type.launch(**options)

        async def launch(*args, **kwargs):
            if args:
                args = (ConfiguredChromium(args[0]), *args[1:])
            else:
                kwargs["chromium"] = ConfiguredChromium(kwargs["chromium"])
            context = await original_launch(*args, **kwargs)
            entries = cookie_entries
            if entries is None:
                domain = {"dy": ".douyin.com", "ks": ".kuaishou.com", "bili": ".bilibili.com", "xhs": ".xiaohongshu.com"}[platform]
                entries = []
                for part in cookies.split(";"):
                    name, sep, value = part.strip().partition("=")
                    if name and sep:
                        entries.append({"name": name, "value": value, "domain": domain, "path": "/"})
            await context.add_cookies(entries)
            if platform == "dy":
                original_new_page = context.new_page

                async def entry_page():
                    context.new_page = original_new_page
                    page = await original_new_page()
                    # The verification document can be ready while other resources are still loading.
                    page.goto = partial(page.goto, wait_until="domcontentloaded")
                    return page

                context.new_page = entry_page
                message = "正在加载抖音页面，确认作品访问权限。"
                store.status(job_id, "running", message, expected=WORKER_STATES)
            if platform == "bili":
                from urllib.parse import urlsplit
                if urlsplit(job["url"]).hostname == "b23.tv":
                    page = await context.new_page()
                    await page.goto(job["url"], wait_until="domcontentloaded", timeout=30000)
                    from crawler_service.store import platform_for_url
                    if platform_for_url(page.url) != "bili":
                        raise ValueError("B站短链接未跳转到有效的视频页面。")
                    config.BILI_SPECIFIED_ID_LIST = [page.url]
                    await page.close()
            return context

        crawler.launch_browser = launch
        if platform == "dy":
            bind_douyin_work(crawler, target_url, collect)
        if platform == "dy" and verification is not None:
            from playwright.async_api import async_playwright
            async with async_playwright() as browser:
                await asyncio.wait_for(run_work_tab(crawler, browser, headless=config.HEADLESS),
                                       timeout=24 * 60 * 60)
        else:
            await asyncio.wait_for(crawler.start(), timeout=24 * 60 * 60)
        if verification_required:
            raise PlatformVerificationRequired()
        if login_expired:
            raise LoginExpired()
        if pager.exhausted and not pager.issues:
            store.status(job_id, "completed", "一级评论及子评论接口均已遍历到末页；范围为当前账号可见的评论。", expected=WORKER_STATES)
        else:
            current = store.job(job_id)
            message = "平台未开始返回评论，请检查作品链接或平台验证状态。"
            if pager.issues:
                message = pager.issues[0]
            elif platform == "dy" and not pager.started:
                message = "抖音作品详情阶段未进入评论分页。已保留授权。"
            store.status(job_id, "partial" if current["total"] else "blocked", message, expected=WORKER_STATES)
    except PlatformVerificationRequired:
        current = store.job(job_id)
        if verification is not None:
            message = mv.STOPPED
        elif not config.HEADLESS:
            message = "抖音人机验证未完成，评论采集已停止。授权已保留，可重试并在抓取窗口完成验证。"
        elif sys.platform == "win32":
            message = "抖音要求人机验证，评论采集已停止。请在本机评论中心点击“继续抓取”，并在采集窗口完成验证。授权已保留。"
        else:
            message = "抖音要求人机验证，服务器的采集窗口已暂停。授权和已有评论已保留。"
        store.status(job_id, "partial" if current["total"] else "blocked",
                     message, expected=WORKER_STATES)
    except PageIssue as exc:
        current = store.job(job_id)
        store.status(job_id, "partial" if current["total"] else "blocked",
                     f"{exc} 授权和已有评论已保留。", expected=WORKER_STATES)
    except PlatformAuthorizationUnconfirmed:
        current = store.job(job_id)
        store.status(job_id, "partial" if current["total"] else "blocked",
                     f"{platform_name}暂未确认账号登录，评论采集已停止。授权已保留，请前往“平台 Cookies 授权”检查后重试。",
                     expected=WORKER_STATES)
    except LoginExpired:
        if credentials and credential_revision is not None and not managed:
            credentials.expire(owner, platform, revision=credential_revision)
        store.status(job_id, "needs_login",
                     f"{platform_name}登录已失效，请前往“平台 Cookies 授权”重新授权。已保存评论保留。", expected=WORKER_STATES)
    except BaseException as exc:
        current = store.job(job_id)
        detail = str(exc)
        if "BrowserType.launch" in detail and "mkdtemp" in detail and any(code in detail for code in ("EPERM", "EACCES")):
            message = "因本机临时目录权限不足，抓取浏览器未能启动。请双击 restart.bat 修复环境后继续。已有登录授权保留。"
        elif platform == "dy" and (interactive or verification is not None) and type(exc).__name__ == "TimeoutError":
            if "BrowserType.launch" in detail:
                stage = "启动"
            elif "Page.goto" in detail:
                stage = "加载抖音页面"
            else:
                stage = "等待页面响应"
            message = f"抖音作品页加载失败，{stage}超时。授权和已有评论已保留。"
        else:
            message = capture_failure(exc, platform, current["total"])
        store.status(job_id, "partial" if current["total"] else "blocked", message, expected=WORKER_STATES)
    finally:
        if client_class is not None and original_pong is not None:
            client_class.pong = original_pong
        if client_class is not None and original_short_resolver is not None:
            client_class.resolve_short_url = original_short_resolver
        if crawler and getattr(crawler, "browser_context", None):
            try:
                await crawler.browser_context.close()
            except Exception:
                pass
        os.chdir(original_dir)


if __name__ == "__main__":
    fd = os.environ.pop("VI_COMMENT_VIEW_FD", None)
    if fd is not None:
        with socket.socket(fileno=int(fd)) as stream:
            stream.set_inheritable(False)
            asyncio.run(run(sys.argv[1], verification=stream))
    else:
        asyncio.run(run(sys.argv[1], interactive="--interactive" in sys.argv[2:]))
