"""Regression checks for stalled Douyin jobs and ordinary work-page responses."""
import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from crawler_service import manual_verification as mv
from crawler_service.douyin_pages import WorkPage
from crawler_service.store import Store


def test_preflight_cannot_claim_first_page_or_hide_real_response():
    work = WorkPage(SimpleNamespace(playwright_page=None), "123", None)
    url = "https://www.douyin.com/aweme/v1/web/comment/list/?cursor=0&aweme_id=123"
    work.capture(SimpleNamespace(request=SimpleNamespace(method="OPTIONS"), url=url))
    assert not work.first.is_set()
    real = SimpleNamespace(request=SimpleNamespace(method="GET"), url=url)
    work.capture(real)
    assert work.responses["", 0] is real


def test_work_url_does_not_require_an_upstream_video_detail_call():
    from crawler_service.worker import bind_douyin_work
    seen = []
    async def collect(client, video):
        seen.append((client, video))
    crawler = SimpleNamespace(dy_client=object())
    bind_douyin_work(crawler, "https://www.douyin.com/note/123", collect)
    asyncio.run(crawler.get_specified_awemes())
    assert seen == [(crawler.dy_client, "123")]


@pytest.mark.parametrize("with_page", [False, True])
def test_idle_watchdog_preserves_data_and_checkpoints(tmp_path, monkeypatch, with_page):
    from crawler_service import api
    db = Store(tmp_path/"comments.db")
    key = db.create("owner", "https://www.douyin.com/video/123")["id"]
    db.status(key, "running")
    if with_page:
        db.save_checkpoint(key, "roots", 17, False)
    before = db.checkpoint(key,"roots")
    killed = []
    class Process:
        def wait(self, timeout):
            if killed:
                return -15
            raise subprocess.TimeoutExpired("worker", timeout)
    process = Process()
    monkeypatch.setattr(api, "store", db)
    monkeypatch.setattr(api, "stop_process", killed.append)
    monkeypatch.setattr(api, "DY_IDLE_SECONDS", 0)
    assert api.wait_douyin(process, key) == -15
    job = db.job(key)
    assert killed == [process] and job["status"] == "blocked"
    assert mv.eligible(job) and db.checkpoint(key, "roots") == before


def test_watchdog_does_not_interrupt_verification_or_recent_progress(tmp_path, monkeypatch):
    from crawler_service import api
    db = Store(tmp_path/"comments.db")
    key = db.create("owner","https://www.douyin.com/video/123")["id"]
    db.status(key,"running",mv.WAITING)
    monkeypatch.setattr(api, "store", db)
    monkeypatch.setattr(api, "stop_process", lambda _: pytest.fail("healthy worker stopped"))
    monkeypatch.setattr(api, "DY_IDLE_SECONDS", 0)
    class Process:
        calls = 0
        def wait(self, timeout):
            self.calls += 1
            if self.calls == 2:
                monkeypatch.setattr(api,"DY_IDLE_SECONDS",100)
                db.status(key,"running","content")
                db.save_checkpoint(key,"roots",10,False)
            if self.calls < 3:
                raise subprocess.TimeoutExpired("worker",timeout)
            return 0
    assert api.wait_douyin(Process(),key)==0
    assert db.job(key)["pages"] == 1


def test_alternate_host_only_for_real_comment_responses():
    from crawler_service.douyin_pages import response_key
    url = "https://www-hj.douyin.com/aweme/v1/web/comment/list/?aweme_id=123&cursor=0"
    assert response_key(url,"123")==("",0)
    assert not mv.allowed(url)
    assert response_key(url,"456") is None
    for modified in ("http://www-hj.douyin.com","https://www-hj.douyin.com.fake.net",
                     "https://www-hj.douyin.com:444","https://user@www-hj.douyin.com",
                     "https://unverified.douyin.com", "https://www-hj.douyin.com:abc"):
        assert response_key(url.replace("https://www-hj.douyin.com",modified),"123") is None


def test_scroll_accepts_only_same_work_next_page():
    from crawler_service.douyin_pages import WorkPage

    class List:
        @property
        def last(self):
            return self

        async def is_visible(self):
            return True

        async def evaluate(self, js, timeout):
            assert "scrollIntoView" in js
            for video in ("999", "123"):
                url = f"https://www-hj.douyin.com/aweme/v1/web/comment/list/?aweme_id={video}&cursor=5"
                async def json():
                    return {"status_code":0,"comments":[{"aweme_id":"123","cid":"row"}],"cursor":6,"has_more":0}
                work.capture(SimpleNamespace(url=url, status=200, json=json))

    async def verify():
        pass

    async def unexpected(*args):
        pytest.fail("should use normal page response")

    page = SimpleNamespace(url="https://www.douyin.com/video/123", locator=lambda selector: List())
    client = SimpleNamespace(playwright_page=page,get_aweme_comments=unexpected)
    work = WorkPage(client, "123", verify)
    work.first.set()
    result = asyncio.run(work.get_aweme_comments("123",5))
    assert result["comments"][0]["cid"]=="row"
    assert not work.responses


def test_remote_retry_uses_one_tab_for_verification_and_collection():
    from crawler_service.worker import bind_douyin_work, run_work_tab
    log = []
    tab = object()

    class Context:
        async def new_page(self):
            log.append("new")
            return tab

        async def close(self):
            log.append("closed")

    class Crawler:
        async def launch_browser(self, browser, proxy, *, user_agent, headless):
            assert browser == "chromium" and headless and not proxy
            return Context()

        async def create_douyin_client(self, proxy):
            assert self.context_page is tab
            return SimpleNamespace(playwright_page=tab)

        async def start(self):
            pytest.fail("the home page must not be a prerequisite for retry")

    async def collect(client, video):
        assert client.playwright_page is tab
        log.append(video)

    crawler = Crawler()
    bind_douyin_work(crawler, "https://www.douyin.com/video/123", collect)
    asyncio.run(run_work_tab(crawler, SimpleNamespace(chromium="chromium"), headless=True))
    assert log == ["new", "123", "closed"]


def test_page_timeout_does_not_claim_captcha(tmp_path, monkeypatch):
    from crawler_service import api
    monkeypatch.setattr(api, "store", Store(tmp_path/"comments.db"))
    key = api.store.create("owner", "https://www.douyin.com/video/123")["id"]
    previous = "抖音人机验证窗口加载抖音页面超时。授权已保留，可点「继续抓取」重试。"
    api.store.status(key,"blocked",previous)
    result = api.get_job(key,"owner")
    assert mv.needs_work_page(result)
    assert "超时" in result["message"] and "人机验证" not in result["message"]
    assert api.store.job(key)["message"] == previous


def test_visible_pages_are_saved_before_incomplete_replies_and_can_resume(tmp_path):
    from crawler_service.pagination import Pager
    from crawler_service.douyin_pages import PageIssue, EMPTY
    store = Store(tmp_path/"db")
    key = store.create("owner","https://www.douyin.com/video/123")["id"]
    calls = []

    class Browser:
        visible_listing = True
        unavailable = True
        async def get_aweme_comments(self, video, cursor):
            calls.append(cursor)
            item = {"cid":str(101+cursor), "text":"body", "reply_comment_total":1 if cursor==0 else 0}
            return dict(status_code=0,comments=[item],has_more=int(cursor<2),cursor=cursor+1)
        async def get_sub_comments(self, video, root, cursor):
            assert root=="101"
            if self.unavailable:
                raise PageIssue(EMPTY)
            return dict(status_code=0,comments=[{"cid":"12345","text":"reply"}],has_more=0,cursor=1)
    browser = Browser()
    first = Pager(store,key,"dy",0)
    asyncio.run(first.run(browser,"123"))
    assert calls == [0,1,2]
    assert store.job(key)["roots"] == 3
    assert store.checkpoint(key,"dy:list:2")["done"]
    assert not store.checkpoint(key,"roots")["done"]
    assert first.issues and not first.exhausted
    browser.unavailable=False
    second=Pager(store,key,"dy",0)
    asyncio.run(second.run(browser,"123"))
    assert second.exhausted and store.job(key)["total"] == 4
    assert store.checkpoint(key,"roots")["done"]


def test_wrong_reply_parent_never_enters_thread():
    from crawler_service.douyin_pages import PageIssue
    async def response():
        return {"comments":[{"cid":"33","aweme_id":"123","reply_id":"999"}]}
    client=SimpleNamespace(playwright_page=None,get_sub_comments=None)
    work=WorkPage(client,"123",None)
    work.responses["222",0]=SimpleNamespace(status=200,json=response)
    with pytest.raises(PageIssue):
        asyncio.run(work.get_sub_comments("123","222",0))


def test_login_prompt_stops_empty_page_fallback_without_expiring_credentials():
    from crawler_service.douyin_pages import PageIssue
    class Banner:
        async def is_visible(self):
            return True
        @property
        def first(self):
            return self
    class Page:
        url = "https://www.douyin.com/video/123"
        def get_by_text(self, name, exact):
            assert exact and name in ("扫码登录", "密码登录")
            return Banner()
    async def unexpected(*args):
        pytest.fail("no extra request behind a login dialog")
    async def verify():
        pass
    client = SimpleNamespace(playwright_page=Page(), get_aweme_comments=unexpected)
    work = WorkPage(client,"123",verify)
    with pytest.raises(PageIssue, match="登录"):
        asyncio.run(work.get_aweme_comments("123",15))
