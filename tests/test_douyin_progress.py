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
