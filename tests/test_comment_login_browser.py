"""Real offline Chrome transport; only synthetic credentials, no Douyin traffic."""
import os
import time

import pytest

from app.comment_login import LoginManager, TemporaryDouyinBrowser
from local_helper.core import browser_launch_issue
from crawler_service.credentials import CredentialStore
from tests.test_comment_login import wait


@pytest.mark.skipif(os.getenv("HELPER_BROWSER_TEST") != "1", reason="Opt-in installed Chrome/Edge")
@pytest.mark.parametrize("relative_home", [False, True], ids=["absolute-home", "relative-home"])
@pytest.mark.parametrize("login_timing", ["existing", "after-scan"])
def test_incognito_http_only_cookie_reaches_db_then_browser_and_profile_are_gone(tmp_path, relative_home, login_timing):
    if issue := browser_launch_issue():
        pytest.skip(issue)
    observed = {}
    class OfflineBrowser(TemporaryDouyinBrowser):
        def __init__(self):
            home = tmp_path / "temporary"
            if relative_home:
                from pathlib import Path
                home = Path(os.path.relpath(home))
            super().__init__(home)
        def call(self, method, params=None, **kwargs):
            observed.setdefault("commands", []).append(method)
            return super().call(method, params, **kwargs)
        def arguments(self, executable):
            args = super().arguments(executable)
            return args[:-1] + ["--disable-background-networking", "about:blank"]
        def open(self, cancelled):
            super().open(cancelled)
            observed["profile"] = self.profile
            assert not self.cookies()
            targets = self.call("Target.getTargets")["targetInfos"]
            observed["targets"] = targets
            observed["context"] = next(t["browserContextId"] for t in targets if t.get("browserContextId"))
            if login_timing == "existing":
                self.complete_synthetic_login()
            else:
                observed["waiting_for_scan"] = True

        def complete_synthetic_login(self):
            self.call("Storage.setCookies", {"browserContextId": observed["context"], "cookies": [
                {"name": "sessionid", "value": "offline-http-only", "domain": ".douyin.com", "path": "/", "secure": True, "httpOnly": True, "expires": time.time()+60},
                {"name": "private", "value": "not-douyin", "domain": ".example.invalid", "path": "/"},
            ]})

        def cookies(self):
            cookies = super().cookies()
            if observed.get("waiting_for_scan") and not cookies:
                observed["empty_polls"] = observed.get("empty_polls", 0) + 1
                if observed["empty_polls"] == 2:
                    self.complete_synthetic_login()
                    return super().cookies()
            return cookies
    browser = OfflineBrowser()
    original_open = browser.open
    def checked_open(cancelled):
        try:
            original_open(cancelled)
        except Exception as exc:
            observed["startup_error"] = repr(exc)
            observed["process_status"] = browser.process.poll() if browser.process else None
            raise
    browser.open = checked_open
    vault = CredentialStore(tmp_path / "main.db")
    def sync(content, expires):
        assert not observed["profile"].exists()
        assert content == "sessionid=offline-http-only"
        observed["synced"] = True
    manager = LoginManager(browser_factory=lambda: browser, interval=.01)
    started = manager.start("offline-account", vault, sync, lambda: True)
    # Browser startup/cleanup has its own bounded timeout, longer than unit fakes.
    deadline = time.monotonic()+75
    while time.monotonic()<deadline:
        result = manager.status(started["session_id"], "offline-account")
        if result["status"] in {"confirmed", "failed", "cleanup_failed"}: break
        time.sleep(.05)
    assert result["status"] == "confirmed", {key: value for key, value in observed.items() if key != "profile"}
    assert observed["synced"]
    assert not observed["profile"].exists()
    assert vault.load("offline-account", "dy")["content"] == "sessionid=offline-http-only"
    assert b"offline-http-only" not in vault.path.read_bytes()
    assert browser.process.handle is None if hasattr(browser.process, "handle") else browser.process.poll() is not None
