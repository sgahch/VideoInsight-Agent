"""Opt-in native renderer regression; loopback HTML only, no platform credentials."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.comment_login import TemporaryDouyinBrowser
from local_helper.core import browser_launch_issue


@pytest.mark.skipif(os.getenv("BROWSER_RENDER_TEST") != "1", reason="Requires a visible local browser")
def test_login_window_loads_html_and_executes_page_script(tmp_path):
    if issue := browser_launch_issue():
        pytest.skip(issue)
    loaded = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'<!doctype html><title>Login renderer regression</title><h1>renderer-ready</h1><script>window.loginProbe=42</script>')
            loaded.set()
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    browser = TemporaryDouyinBrowser(tmp_path / "login")
    browser.url = url
    try:
        browser.open(threading.Event())
        assert loaded.wait(10), "Login window never requested its loopback HTML page"
        targets = browser.call("Target.getTargets")["targetInfos"]
        target = next(t for t in targets if t.get("url", "").startswith(url) and t.get("type") == "page")
        session = browser.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})["sessionId"]
        deadline = time.monotonic()+30
        value = {}
        while time.monotonic() < deadline:
            result = browser.call("Runtime.evaluate", {"expression": "JSON.stringify({text:document.body?.innerText||'',probe:window.loginProbe})", "returnByValue": True}, session_id=session)
            value = json.loads(result["result"]["value"])
            if value.get("probe") == 42:
                break
            time.sleep(.1)
        assert "renderer-ready" in value["text"]
        assert value["probe"] == 42
    finally:
        try:
            browser.close()
        finally:
            server.shutdown()
