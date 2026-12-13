"""Run as a standalone offline smoke test, using Playwright and a test-only page.
No Douyin traffic, captcha content, production sessions or real comments.
"""
import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dotenv
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright


async def check(data, *, old_error=False):
    os.environ["COMMENT_CRAWLER_STATE"] = str(data)
    os.environ["COMMENT_CRAWLER_TOKEN"] = "offline"
    os.environ["VIDEOINSIGHT_DATA_DIR"] = str(data)
    dotenv.load_dotenv = lambda *a, **kw: False
    from app import comments_api as proxy, account_auth
    from crawler_service import api, manual_verification as mv, worker

    # Two ASGI applications, a fresh database and an isolated administrator session.
    api.verification_supported = lambda: True
    pending = []
    api.schedule = pending.append
    internal = TestClient(api.app, headers={"Authorization":"Bearer offline"})
    def service(method, path, **kwargs):
        result = internal.request(method, path, **kwargs)
        if result.status_code >= 400:
            raise HTTPException(result.status_code, result.json().get("detail"))
        return result.json()
    proxy.service_request = service
    proxy.prepare_account_cookies = lambda *a: None
    account_auth.login_required = lambda: True
    proxy.admin_task_owner = lambda: "account:" + "b" * 32
    application = FastAPI()
    application.include_router(proxy.router)
    application.mount("/static", StaticFiles(directory=ROOT/"web"))
    browser_api = TestClient(application, base_url="https://workspace.test")
    owner = "offline-owner"
    item = api.store.create(owner, "https://www.douyin.com/video/1234567890123456789")
    key = item["id"]
    message = ("抓取未完成（Error）。请检查登录状态、平台验证或服务器 IP 限制，已抓到的数据已保存。"
               if old_error else "抖音要求人机验证，服务器的采集窗口无法交互。授权和已有评论已保留。")
    api.store.status(key, "blocked", message)
    api.store.save_checkpoint(key, "roots", "saved", False)
    errors = []
    async def router(route):
        request = route.request
        u = urlsplit(request.url)
        assert u.hostname == "workspace.test"
        headers = {k:v for k,v in request.headers.items() if k in ("content-type", "origin", "x-client-id")}
        try:
            result = await asyncio.to_thread(browser_api.request, request.method, request.url,
                                             content=request.post_data_buffer, headers=headers)
            if result.status_code >= 400:
                errors.append((u.path, result.status_code, result.text[:140]))
            if u.path.endswith("/verification/view"):
                assert "no-store" in result.headers["cache-control"]
            await route.fulfill(status=result.status_code, body=result.content,
                                content_type=result.headers.get("content-type","application/json"))
        except Exception as error:
            errors.append(str(error))
            await route.abort()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("VI_TEST_CHROME") or None)
        try:
            # A plain page recording pointer events. The URL is fulfilled entirely in memory.
            target = await browser.new_page(viewport={"width":900,"height":480})
            await target.route("**/*", lambda route: route.fulfill(content_type="text/html",
                body="""<!doctype html><meta charset="utf-8"><title>安全验证 · 本地测试</title>
                <h1 style="text-align:center;margin-top:130px;color:#156b65">本地交互测试</h1>
                <script>window.events=[]; for (const kind of ['mousedown','mousemove','mouseup'])
                addEventListener(kind,event=>events.push([kind,event.clientX,event.clientY]))</script>"""))
            await target.goto("https://www.douyin.com/")
            page = await browser.new_page(viewport={"width":1260,"height":900})
            page.set_default_timeout(11000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.route("**/*", router)
            await page.add_init_script("localStorage.setItem('videoinsight_client_id','offline-owner')")
            await page.goto("https://workspace.test/comments?job=" + key)
            async with page.expect_response(lambda r:r.url.endswith("/verify")) as result:
                await page.get_by_role("button", name="从作品页继续" if old_error else "验证并继续").click()
            assert (await result.value).ok, errors
            assert pending == [key] and key in api.verify_retries
            api.store.status(key, "running")
            parent, child = socket.socketpair()
            with parent, child:
                api.views[key] = mv.Channel(parent)
                task = asyncio.create_task(worker.wait_for_douyin_verification(
                    None, api.store, key, interactive=False, page=target, verification=child))
                image = page.locator("#verificationImage")
                await image.wait_for()
                await page.wait_for_function("document.querySelector('#verificationImage').naturalWidth===900")
                await image.scroll_into_view_if_needed()
                if os.getenv("VI_TEST_PREVIEW"):
                    await page.screenshot(path=os.environ["VI_TEST_PREVIEW"])
                await image.click(position={"x":100,"y":80})
                await target.wait_for_function("events.filter(e=>e[0]==='mouseup').length===1")
                await page.set_viewport_size({"width":390, "height":844})
                await page.locator("#verificationZoom").click()
                assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                await page.locator("#verificationZoom").click()
                await image.scroll_into_view_if_needed()
                box = await image.bounding_box()
                y = box["y"] + box["height"] * .5
                await page.mouse.move(box["x"] + box["width"] * .25, y)
                await page.mouse.down()
                await page.mouse.move(box["x"] + box["width"] * .7, y, steps=6)
                await page.mouse.up()
                await target.wait_for_function("events.filter(e=>e[0]==='mouseup').length===2")
                pos = await target.evaluate("events.filter(e=>e[0]!=='mousemove')")
                assert abs(pos[2][1] - 225) < 3 and abs(pos[3][1] - 630) < 3, pos
                await target.evaluate("document.title = '本地测试已完成'")
                assert await asyncio.wait_for(task, 4)
                api.store.status(key, "completed", "本地演示结束")
                api.views.pop(key)
                await page.wait_for_selector("#verificationPanel", state="hidden")
                assert not await image.get_attribute("src")
                assert api.store.checkpoint(key, "roots")["cursor"] == "saved"
                assert not errors, errors
                print("PASS: same job and page, both ASGI routes, private socket, manual input, narrow layout, cleanup")
        finally:
            if errors:
                print("offline fixture errors:", errors[:3])
            await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        asyncio.run(check(Path(temporary), old_error="--old-error" in sys.argv))
