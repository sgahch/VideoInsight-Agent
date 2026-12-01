from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
from crawler_service.pagination import Pager
from crawler_service.runtime import browser_options, runtime_status, state_dir as runtime_state_dir, upstream_dir
from crawler_service.store import Store
from crawler_service.cookie_storage import cookie_path
from crawler_service.engines import ENGINES, WORKER_STATES
from crawler_service.credentials import CredentialStore, CredentialError, LoginExpired, service_owner


class PlatformVerificationRequired(Exception):
    pass


async def wait_for_douyin_verification(client, store, job_id, *, interactive, page=None):
    if page is None:
        page = getattr(client, "playwright_page", None)
    if page is None:
        return False
    def challenge(title):
        return any(word in title for word in ("验证码", "安全验证", "人机验证"))
    if not challenge(await page.title()):
        return False
    if not interactive:
        raise PlatformVerificationRequired()
    store.status(job_id, "running", "抖音要求人机验证，请在弹出的抓取浏览器中手动完成验证；授权已保留，最多等待 3 分钟。", expected=WORKER_STATES)
    deadline = asyncio.get_running_loop().time() + 180
    while challenge(await page.title()):
        if asyncio.get_running_loop().time() >= deadline:
            raise PlatformVerificationRequired()
        current = store.job(job_id)
        if current["status"] not in WORKER_STATES:
            raise asyncio.CancelledError()
        await asyncio.sleep(1)
    return True


async def check_douyin_account_page(browser_context, store, job_id, *, interactive):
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
        await wait_for_douyin_verification(None, store, job_id, interactive=interactive, page=page)
        try:
            await page.wait_for_function("localStorage.getItem('HasUserLogin') === '1'", timeout=6000)
        except Exception:
            await wait_for_douyin_verification(None, store, job_id, interactive=interactive, page=page)
            return False
        return True
    finally:
        await page.close()


async def run(job_id: str):
    state_dir = runtime_state_dir()
    store = Store(state_dir / "comments.db")
    job = store.job(job_id)
    if not job or job.get("source") == "local-browser" or job["status"] not in WORKER_STATES:
        return
    platform = job["platform"]
    if job["engine"] not in ENGINES or (platform != "bili" and job["engine"] != "mediacrawler"):
        store.status(job_id, "blocked", "任务保存的评论引擎无效，已停止；请检查配置和任务记录。", expected=WORKER_STATES)
        return
    authorization = cookie_path(state_dir, platform, job["owner"])
    database_credential, credential_revision = False, None
    credentials = CredentialStore(state_dir / "comments.db") if platform == "dy" else None
    meta = credentials.public(service_owner(job["owner"]), platform) if credentials else {}
    if meta.get("stored"):
        database_credential = True
        try:
            saved = credentials.load(service_owner(job["owner"]), platform)
        except CredentialError:
            saved = None
        if not saved:
            store.status(job_id, "needs_login", "抖音授权已过期或不可用，请点击“登录抖音”重新扫码。", expected=WORKER_STATES)
            return
        cookies, credential_revision = saved["content"], saved["revision"]
    else:
        cookies = authorization.read_text(encoding="utf-8").strip() if authorization.exists() else ""
    if not cookies:
        store.status(job_id, "needs_login", "请先在评论中心导入该平台的登录 Cookies，再点击继续。", expected=WORKER_STATES)
        return
    # Dispatch by the persisted job, never today's environment switch.
    if platform == "bili" and job["engine"] == "bilibili_api":
        from crawler_service.bilibili_collector import run as run_bilibili
        await run_bilibili(store, job, cookies)
        return
    pager = Pager(store, job_id, platform)
    crawler = None
    client_class, original_pong = None, None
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
        # Local Windows users must be able to complete a platform challenge.
        # Use a temporary context; login state is still persisted only in SQLite.
        config.HEADLESS = not (platform == "dy" and sys.platform == "win32")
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
        # No full comment text or credentials in container logs.
        logging.getLogger("MediaCrawler").setLevel(logging.ERROR)
        module_name, class_name, client_name, method_name = {
            "dy": ("douyin", "DouYinCrawler", "DouYinClient", "get_aweme_all_comments"),
            "ks": ("kuaishou", "KuaishouCrawler", "KuaiShouClient", "get_video_all_comments"),
            "bili": ("bilibili", "BilibiliCrawler", "BilibiliClient", "get_video_all_comments"),
            "xhs": ("xhs", "XiaoHongShuCrawler", "XiaoHongShuClient", "get_note_all_comments"),
        }[platform]
        core = importlib.import_module(f"media_platform.{module_name}.core")
        logging.getLogger("MediaCrawler").setLevel(logging.ERROR)
        client_module = importlib.import_module(f"media_platform.{module_name}.client")
        client_class = getattr(client_module, client_name)
        login_expired = False
        if platform == "dy" and database_credential:
            original_pong = client_class.pong
            async def authenticated_pong(client, *args, **kwargs):
                interactive = not config.HEADLESS
                await wait_for_douyin_verification(client, store, job_id, interactive=interactive)
                authenticated = await original_pong(client, *args, **kwargs)
                context = kwargs.get("browser_context") or (args[0] if args else None)
                if not authenticated and context is not None:
                    authenticated = await check_douyin_account_page(context, store, job_id, interactive=interactive)
                    if authenticated:
                        await client.update_cookies(browser_context=context)
                if not authenticated:
                    store.status(job_id, "running", "抖音账号页暂未确认登录，正在请求评论。已保留授权。", expected=WORKER_STATES)
                # Credentials are already loaded. Let the platform accept or reject
                # this request; upstream's fallback would re-import the same Cookies.
                return True
            client_class.pong = authenticated_pong

        async def collect(client, *args, **kwargs):
            nonlocal login_expired
            video_id = args[0] if args else kwargs.get("aweme_id") or kwargs.get("photo_id") or kwargs.get("video_id") or kwargs.get("note_id")
            token = (args[1] if len(args) > 1 else kwargs.get("xsec_token", "")) if platform == "xhs" else ""
            try:
                return await pager.run(client, str(video_id), token)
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
        original_launch = crawler.launch_browser

        class ConfiguredChromium:
            """Use bundled Chromium or an explicitly selected local browser."""
            def __init__(self, browser_type):
                self.browser_type = browser_type

            def __getattr__(self, name):
                return getattr(self.browser_type, name)

            async def launch(self, **options):
                options.pop("channel", None)
                options.update(browser_options())
                return await self.browser_type.launch(**options)

        async def launch(*args, **kwargs):
            if args:
                args = (ConfiguredChromium(args[0]), *args[1:])
            else:
                kwargs["chromium"] = ConfiguredChromium(kwargs["chromium"])
            context = await original_launch(*args, **kwargs)
            domain = {"dy": ".douyin.com", "ks": ".kuaishou.com", "bili": ".bilibili.com", "xhs": ".xiaohongshu.com"}[platform]
            entries = []
            for part in cookies.split(";"):
                name, sep, value = part.strip().partition("=")
                if name and sep:
                    entries.append({"name": name, "value": value, "domain": domain, "path": "/"})
            await context.add_cookies(entries)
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
        await asyncio.wait_for(crawler.start(), timeout=24 * 60 * 60)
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
        store.status(job_id, "partial" if current["total"] else "blocked",
                     "抖音要求人机验证，抓取已停止；登录授权已保留。请在本机可见抓取窗口手动完成验证后继续。", expected=WORKER_STATES)
    except LoginExpired:
        credentials.expire(service_owner(job["owner"]), platform, revision=credential_revision)
        store.status(job_id, "needs_login", "抖音登录已失效，请点击“登录抖音”重新扫码；已保存评论保留。", expected=WORKER_STATES)
    except BaseException as exc:
        current = store.job(job_id)
        detail = str(exc)
        if "BrowserType.launch" in detail and "mkdtemp" in detail and any(code in detail for code in ("EPERM", "EACCES")):
            message = "抓取浏览器启动失败：本机临时目录权限不足。请双击项目 restart.bat 修复启动环境后点击继续；已有登录授权保留，无需重新扫码。"
        else:
            message = f"抓取未完成（{type(exc).__name__}）。请检查登录状态、平台验证或服务器 IP 限制，已抓到的数据已保存。"
        store.status(job_id, "partial" if current["total"] else "blocked", message, expected=WORKER_STATES)
    finally:
        if client_class is not None and original_pong is not None:
            client_class.pong = original_pong
        if crawler and getattr(crawler, "browser_context", None):
            try:
                await crawler.browser_context.close()
            except Exception:
                pass
        os.chdir(original_dir)


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
