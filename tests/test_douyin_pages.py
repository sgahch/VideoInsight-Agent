"""No network or third-party credentials. Exercise real pagination and persistence."""
import asyncio
from types import SimpleNamespace

import pytest

from crawler_service import manual_verification as mv
from crawler_service.pagination import Pager
from crawler_service.store import Store

OLD = "抖音评论接口未返回可用分页（DataFetchError）。授权已保留。"
URL = "https://www.douyin.com/video/1234"
PATH = "https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=1234&cursor=0"


def test_existing_first_page_failure_can_open_the_same_job():
    job = dict(platform="dy", status="blocked", message=OLD)
    assert mv.eligible(job)
    assert mv.eligible(dict(job, status="partial"))
    for fields in ({"status":"running"}, {"platform":"ks"}, {"source":"local-browser"}, {"status":"completed"}):
        assert not mv.eligible(dict(job, **fields))


class DataFetchError(Exception):
    pass


def test_failed_request_does_not_retry_a_denial_or_leak_the_response(tmp_path):
    from crawler_service.douyin_pages import PageIssue
    seen = []
    async def rejected(*args):
        seen.append(args)
        raise DataFetchError("account blocked, blocked")
    with pytest.raises(PageIssue, match="拒绝"):
        asyncio.run(Pager(None, "", "dy", 0).call(rejected, "1234", 0))
    assert len(seen) == 1
    async def html(*args):
        raise DataFetchError("Expecting value, <html>sessionid=secret</html>")
    with pytest.raises(PageIssue, match="网页") as error:
        asyncio.run(Pager(None, "", "dy", 0).call(html))
    assert "secret" not in str(error.value)


class Response:
    def __init__(self, url=PATH, data=None, status=200):
        self.url, self.status, self.data = url, status, data

    async def json(self):
        return self.data


def row(cid="15", replies=0):
    return {"cid":cid, "text":"hello", "aweme_id":"1234", "reply_comment_total":replies}


def page(items, more=0, cursor=1):
    return {"status_code":0, "comments":items, "has_more":more, "cursor":cursor}


def test_only_exact_work_and_cursor_are_accepted():
    from crawler_service.douyin_pages import response_key
    assert response_key(PATH, "1234") == ("", 0)
    for url in [PATH.replace("1234","12345"), PATH.replace("www.","www.douyin.com.evil."),
                PATH.replace("https:", "http:"), PATH+"&aweme_id=1234", PATH.replace("cursor=0","cursor=null")]:
        assert response_key(url, "1234") is None


@pytest.mark.parametrize("blocked", [False, True])
def test_same_page_data_reaches_store_or_stops_on_denial(tmp_path, blocked):
    from crawler_service.douyin_pages import WorkPage, PageIssue
    store = Store(tmp_path/"db.sqlite")
    job = store.create("user", URL)
    pager = Pager(store, job["id"], "dy", 0)
    events = []
    class Browser:
        url = URL
        context = object()
        def on(self, event, fn):
            assert event == "response"
            self.listener = fn
        def remove_listener(self, event, fn):
            assert fn == self.listener
            self.listener = None
        async def goto(self, url, **kwargs):
            assert url == URL
            events.append("opened")
            self.listener(Response(PATH.replace("1234","9999"), page([row("other")])))
            self.listener(Response(PATH, page([row("1",1)], 1), 403 if blocked else 200))
        async def title(self):
            return "作品"
    class Client:
        playwright_page = Browser()
        async def update_cookies(self, browser_context):
            assert browser_context is self.playwright_page.context
            events.append("refreshed")
        async def get_aweme_comments(self, video, cursor):
            assert cursor == 1
            events.append("second")
            return page([row("2")], cursor=2)
        async def get_sub_comments(self, video, root, cursor):
            assert root == "1" and cursor == 0
            events.append("reply")
            return page([row("3")])
    async def verify():
        events.append("checked")
    async def exercise():
        async with WorkPage(Client(), "1234", verify) as work:
            await pager.run(work, "1234")
    if blocked:
        with pytest.raises(PageIssue, match="拒绝"):
            asyncio.run(exercise())
        assert not pager.exhausted and store.job(job["id"])["total"] == 0
        assert "second" not in events
    else:
        asyncio.run(exercise())
        assert pager.exhausted and store.job(job["id"])["total"] == 3
        assert events.index("refreshed") < events.index("reply") < events.index("second")
    assert Client.playwright_page.listener is None


@pytest.mark.parametrize("invalid", [None, {}, "bad"])
def test_invalid_comment_list_never_counts_as_empty_completion(invalid):
    async def fetch(*args):
        return page(invalid)
    with pytest.raises(ValueError):
        asyncio.run(Pager(None, "", "dy", 0).root_page(SimpleNamespace(get_aweme_comments=fetch), "1234","",0))
