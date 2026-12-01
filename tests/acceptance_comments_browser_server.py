"""Offline comments acceptance: real main HTTP proxy -> service -> worker -> Store.

Run with ``python tests/acceptance_comments_browser_server.py --port 0``.
Only the Bilibili platform client is synthetic. The service's normal subprocess
executor launches this file in --worker mode to install that platform boundary.
No production databases, dotenv, browser profiles, ASR or paid LLM are used.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output" / "acceptance-comments"
COOKIE = "SESSDATA=synthetic-acceptance-only; bili_jct=synthetic"
URL = "https://www.bilibili.com/video/av900001"
CANCEL_URL = "https://www.bilibili.com/video/av900002"
ROOT_ID = "1124"


def isolated_environment(data: Path, service_url: str = "") -> None:
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", VIDEOINSIGHT_MOCK_MODE="true",
        VIDEOINSIGHT_AUTH_PASSWORD_HASH="", VIDEOINSIGHT_AUTH_TOKEN="",
        VIDEOINSIGHT_REGISTRATION_ENABLED="false", VIDEOINSIGHT_DB_PATH=str(data / "main.db"),
        VIDEOINSIGHT_TMP_DIR=str(data / "tmp"), VIDEOINSIGHT_MEDIA_DIR=str(data / "media"),
        VIDEOINSIGHT_RESULTS_DIR=str(data / "results"), VIDEOINSIGHT_CLEANUP_INTERVAL_HOURS="0",
        COMMENT_CRAWLER_STATE=str(data / "service"), COMMENT_CRAWLER_BILI_ENGINE="bilibili_api",
        COMMENT_CRAWLER_URL=service_url, COOKIE_QR_BROWSER_URL="", LLM_PROVIDER="mock",
        ASR_PROVIDER="mock", ASR_FREE_ONLY="true", QWEN_ASR_AUTHORIZED="false",
        QWEN_FALLBACK_AUTHORIZED="false", YTDLP_COOKIES_FILE="", YTDLP_COOKIES_FROM_BROWSER="",
        MEDIA_CRAWLER_API_URL="", MEDIA_CRAWLER_OUTPUT_DIR="",
    )
    for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "SILICONFLOW_API_KEY",
                 "QWEN_ASR_API_KEY", "CLOUDFLARE_API_TOKEN", "VIDEOINSIGHT_SMTP_PASSWORD"):
        os.environ[name] = ""


def forbid_external_network() -> None:
    """Enforce loopback networking in the fixture parent and worker subprocesses."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def local(host):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except (ValueError, TypeError):
            return False

    def connect(sock, address):
        if isinstance(address, tuple) and not local(address[0]):
            raise OSError("Acceptance fixture blocks external networking")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if isinstance(address, tuple) and not local(address[0]):
            raise OSError("Acceptance fixture blocks external networking")
        return original_connect_ex(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not local(host):
            raise OSError("Acceptance fixture blocks external DNS")
        return original_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.getaddrinfo = getaddrinfo


def raw_comment(cid: int, *, parent: int = 0, root: int = 0) -> dict:
    index = cid - (2000 if root else 1000)
    return {
        "rpid": cid, "parent": parent, "root": root,
        "content": {"message": (f"合成回复 {index}" if root else f"合成主评论 {index}")
                    + " <script>不会执行</script> 中文,逗号\n第二行", "pictures": []},
        "member": {"uname": f"合成观众 {index}"},
        "like": 1000 + index if root else index,
        "ctime": 1700000000 + index + (1000 if root else 0),
        "rcount": 25 if cid == int(ROOT_ID) else 0,
    }


class SyntheticBilibiliClient:
    def __init__(self, cookies: str):
        if cookies != COOKIE:
            raise ValueError("Synthetic fixture cookies required")

    async def validate(self):
        return True

    async def info(self, url):
        if url not in (URL, CANCEL_URL):
            raise ValueError("Only synthetic fixture videos are supported")
        return {"aid": 900002 if url == CANCEL_URL else 900001,
                "title": "隔离评论验收", "stat": {"reply": 150}}

    async def roots(self, aid, order, offset):
        if aid not in (900001, 900002) or order != "time" or offset not in ("", "50", "100"):
            raise ValueError("Unexpected synthetic roots cursor")
        start = int(offset or 0)
        stop = min(start + 50, 125)
        return {"replies": [raw_comment(1000 + i) for i in range(start, stop)],
                "cursor": {"is_end": stop == 125,
                           "pagination_reply": {"next_offset": str(stop)}}}

    async def replies(self, aid, root, page):
        if str(root) != ROOT_ID or page not in (1, 2):
            raise ValueError("Unexpected synthetic replies cursor")
        start, stop = (page - 1) * 20, min(page * 20, 25)
        return {"replies": [raw_comment(2000 + i, root=int(ROOT_ID),
                                       parent=int(ROOT_ID) if i == 0 else 2000)
                            for i in range(start, stop)],
                "page": {"num": page, "size": 20, "count": 25}}

    async def aclose(self):
        pass


def run_worker(job_id: str, data: Path) -> None:
    isolated_environment(data)
    forbid_external_network()
    sys.path.insert(0, str(ROOT))
    from crawler_service import bilibili_client, worker
    bilibili_client.BilibiliClient = SyntheticBilibiliClient
    asyncio.run(worker.run(job_id))


def listening_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(2048)
    return sock


def start_servers(port: int, data: Path):
    import uvicorn
    service_socket, main_socket = listening_socket(0), listening_socket(port)
    service_url = f"http://127.0.0.1:{service_socket.getsockname()[1]}"
    base_url = f"http://127.0.0.1:{main_socket.getsockname()[1]}"
    isolated_environment(data, service_url)
    os.environ["COMMENT_CRAWLER_TOKEN"] = secrets.token_urlsafe(32)
    forbid_external_network()
    sys.path.insert(0, str(ROOT))
    from crawler_service import api as service

    # Keep service.execute/schedule/retry/cancel unchanged; inject the client in
    # its normal worker subprocess without requiring a production extension hook.
    original_popen = subprocess.Popen

    def platform_worker_popen(args, *popen_args, **kwargs):
        if isinstance(args, list) and len(args) == 4 and args[1:3] == ["-m", "crawler_service.worker"]:
            args = [args[0], str(Path(__file__).resolve()), "--worker", args[3], "--data", str(data)]
        return original_popen(args, *popen_args, **kwargs)

    service.subprocess.Popen = platform_worker_popen
    from app import main

    @main.app.middleware("http")
    async def fixture_browser_network(request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; font-src 'self' data:; object-src 'none'"
        )
        return response

    @main.app.get("/fixture/facts")
    def facts():
        return {"isolated": True, "external_network": "blocked", "llm": "mock",
                "service_database": str(service.store.path), "worker_subprocess": True,
                "counts": {"roots": 125, "replies": 25, "total": 150}}

    servers = []
    for app, sock in ((service.app, service_socket), (main.app, main_socket)):
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        servers.append((server, thread))
    deadline = time.monotonic() + 30
    while not all(server.started for server, _ in servers):
        if time.monotonic() > deadline or not all(thread.is_alive() for _, thread in servers):
            raise RuntimeError("Acceptance HTTP servers failed to start")
        time.sleep(0.05)
    fixture = {"base_url": base_url, "comments_url": base_url + "/comments", "data": str(data),
               "video_url": URL, "cancel_video_url": CANCEL_URL, "cookie": COOKIE,
               "root_id": ROOT_ID, "root_count": 125, "reply_count": 25, "total": 150,
               "pid": os.getpid(), "checks": str(ROOT / "tests" / "acceptance_comments_browser_checks.mjs")}
    # cookie is synthetic, but keep even synthetic credentials out of printed status.
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "active.json").write_text(json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8")
    return fixture, servers


def http_smoke(fixture: dict) -> dict:
    """Exercise real HTTP and worker persistence; leave browser acceptance to Ego."""
    import httpx
    owner, other = "http-smoke-" + uuid4().hex, "http-other-" + uuid4().hex
    with httpx.Client(base_url=fixture["base_url"], trust_env=False, timeout=30,
                      headers={"X-Client-Id": owner}) as client:
        assert client.get("/").status_code == client.get("/comments").status_code == 200
        assert client.get("/fixture/facts").json()["external_network"] == "blocked"
        created = client.post("/comment-api/jobs", json={"url": URL})
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]

        def wait_status(status):
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                job = client.get(f"/comment-api/jobs/{job_id}").json()
                if job["status"] == status:
                    return job
                if job["status"] in {"blocked", "failed", "partial"}:
                    raise AssertionError(job)
                time.sleep(0.1)
            raise AssertionError(f"Worker did not reach {status}")

        wait_status("needs_login")
        saved = client.put("/comment-api/platforms/bili/cookies", json={"content": COOKIE})
        assert saved.status_code == 200, saved.text
        assert client.post(f"/comment-api/jobs/{job_id}/retry").status_code == 200
        completed = wait_status("completed")
        assert (completed["total"], completed["roots"], completed["replies"]) == (150, 125, 25)
        assert completed["crawl_report"]["accessible_scope_verified"] is True
        page = client.get(f"/comment-api/jobs/{job_id}/comments", params={"scope": "roots", "sort": "likes", "top": 10}).json()
        assert len(page["items"]) == 10 and page["items"][0]["comment_id"] == ROOT_ID
        reply_page = client.get(f"/comment-api/jobs/{job_id}/comments", params={"scope": "replies", "root_id": ROOT_ID, "limit": 20}).json()
        assert len(reply_page["items"]) == 20 and reply_page["total"] == 25
        export = client.get(f"/comment-api/jobs/{job_id}/export", params={"format": "jsonl"})
        exported = [json.loads(line) for line in export.text.splitlines()]
        assert export.status_code == 200 and len(exported) == 150
        assert any(row["root_comment_id"] == ROOT_ID for row in exported)
        for path in (f"/comment-api/jobs/{job_id}", f"/comment-api/jobs/{job_id}/comments", f"/comment-api/jobs/{job_id}/export"):
            assert client.get(path, headers={"X-Client-Id": other}).status_code == 404
        assert client.get("/comment-api/jobs", headers={"X-Client-Id": other}).json() == []
        client.delete("/comment-api/platforms/bili/cookies")
    return {"http_smoke": "passed", "real_worker_subprocess": True, "needs_login_retry": True,
            "total": len(exported), "top10": True, "replies": 25, "owner_isolation": True,
            "data": fixture["data"]}


def cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--worker")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.worker:
        if args.data is None:
            parser.error("--worker requires --data")
        run_worker(args.worker, args.data.resolve())
        return
    data = (args.data or OUTPUT / uuid4().hex).resolve()
    # A custom location must also be a fresh fixture folder below this output.
    if not data.is_relative_to(OUTPUT.resolve()) or data.exists():
        parser.error("--data must be a new directory inside output/acceptance-comments")
    fixture, servers = start_servers(args.port, data)
    print(json.dumps({"base_url": fixture["base_url"], "status_file": str(OUTPUT / "active.json"),
                      "isolated_data": str(data), "pid": os.getpid()}, ensure_ascii=False), flush=True)
    try:
        if args.smoke:
            result = http_smoke(fixture)
            (OUTPUT / "http-smoke.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False), flush=True)
        else:
            while all(thread.is_alive() for _, thread in servers):
                time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        for server, _ in servers:
            server.should_exit = True
        for _, thread in servers:
            thread.join(timeout=5)


if __name__ == "__main__":
    cli()
