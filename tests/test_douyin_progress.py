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
