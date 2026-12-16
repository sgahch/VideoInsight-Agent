from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from crawler_service import manual_verification as mv
from crawler_service.runtime import PROJECT_ROOT, runtime_status, state_dir
from crawler_service.store import CommentScope, CommentSort, PLATFORMS, Store
from crawler_service.cookie_storage import cookie_path
from crawler_service.engines import WORKER_STATES, configured_bili_engine, engine_for_platform
from crawler_service.store import platform_for_url
from crawler_service.credentials import CredentialConflict, CredentialError, CredentialStore, cookie_expiry, service_owner
from crawler_service.exports import ExportFormat, export_response

STATE = state_dir()
REPLICA_PLATFORMS = {"ks", "dy", "bili"}
store = Store(STATE / "comments.db")
pool = ThreadPoolExecutor(max_workers=1)
lock = threading.RLock()
scheduled: set[str] = set()
executing: set[str] = set()
retry_requested: set[str] = set()
interactive_retries: set[str] = set()
verify_retries: set[str] = set()
views: dict[str, mv.Channel] = {}


def verification_supported():
    return sys.platform.startswith("linux")
processes: dict[str, subprocess.Popen] = {}


@asynccontextmanager
async def lifespan(_):
    configured_bili_engine()
    store.recover()
    yield
    with lock:
        for process in processes.values():
            stop_process(process)
    pool.shutdown(wait=False, cancel_futures=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def authorize(request: Request, call_next):
    if request.url.path != "/health":
        token = os.environ.get("COMMENT_CRAWLER_TOKEN", "")
        given = request.headers.get("authorization", "")
        if not token or not secrets.compare_digest(given.encode(), f"Bearer {token}".encode()):
            return Response(status_code=401)
    response = await call_next(request)
    if request.url.path == "/platforms" or request.url.path.startswith("/platforms/") or request.url.path.endswith("/verification/view"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.exception_handler(RequestValidationError)
async def validate_request_error(request: Request, exc: RequestValidationError):
    path = request.url.path
    if path.startswith("/platforms/") and path.endswith(("/cookies", "/credential")):
        return JSONResponse({"detail": "平台授权请求格式无效。"}, status_code=422)
    return await request_validation_exception_handler(request, exc)


def owned(job_id: str, owner: str):
    job = store.job(job_id, owner)
    if not job:
        raise HTTPException(status_code=404, detail="评论任务不存在。")
    return job


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except (FileNotFoundError, subprocess.TimeoutExpired):
        process.terminate()


DY_IDLE_SECONDS = 120


def wait_douyin(process, job_id):
    """A hung browser must not monopolize the single queue worker."""
    while True:
        try:
            return process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        with lock:
            job = store.job(job_id)
            if job and job["status"] == "running":
                # The human-only viewer has its own three-minute timeout.
                limit = 200 if job["message"] == mv.WAITING else DY_IDLE_SECONDS
                if time.time() - job["updated"] < limit:
                    continue
                message = (mv.STOPPED if job["message"] == mv.WAITING else
                           f"{mv.PAGE_FAILED}，连续 {limit} 秒未取得新进度，已释放队列。"
                           "授权和已保存的评论均已保留，可从作品页继续。")
                if not store.status(job_id, "partial" if job["total"] else "blocked",
                                    message, expected=("running",)):
                    continue
            stop_process(process)
        try:
            return process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return process.wait(timeout=5)


def execute(job_id: str):
    try:
        with lock:
            executing.add(job_id)
            verify = job_id in verify_retries
            verify_retries.discard(job_id)
            interactive = job_id in interactive_retries
            interactive_retries.discard(job_id)
            job = store.job(job_id)
            if not job or job.get("source") == "local-browser" or job["status"] != "queued":
                return
            message = ("正在打开抖音抓取窗口。如果出现人机验证，请在该窗口手动完成。" if interactive
                       else "正在逐页抓取一级评论和子评论。")
            if not store.status(job_id, "running", message, expected=("queued",)):
                return
            options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
            env = {**os.environ, "COMMENT_CRAWLER_STATE": str(STATE)}
            command = [sys.executable, "-m", "crawler_service.worker", job_id]
            if interactive:
                command.append("--interactive")
            if verify and verification_supported() and job["platform"] == "dy":
                parent, child = socket.socketpair()
                views[job_id] = mv.Channel(parent)
                env["VI_COMMENT_VIEW_FD"] = str(child.fileno())
                options["pass_fds"] = (child.fileno(),)
            else:
                child = None
            try:
                process = subprocess.Popen(command,
                                           cwd=PROJECT_ROOT, env=env, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, **options)
            finally:
                if child is not None:
                    child.close()
            processes[job_id] = process
        if job["platform"] == "dy" and sys.platform.startswith("linux"):
            code = wait_douyin(process, job_id)
        else:
            code = process.wait()
        job = store.job(job_id)
        if job["status"] == "running":
            store.status(job_id, "partial" if job["total"] else "failed", f"抓取进程已中断（退出码 {code}），可点击继续。", expected=("running",))
    except Exception as exc:
        job = store.job(job_id)
        if job and job["status"] == "running":
            store.status(job_id, "partial" if job["total"] else "failed",
                         f"无法启动抓取进程（{type(exc).__name__}），请检查该任务引擎的运行环境后继续。", expected=("running",))
    finally:
        with lock:
            channel = views.pop(job_id, None)
            if channel:
                channel.sock.close()
            processes.pop(job_id, None)
            scheduled.discard(job_id)
            executing.discard(job_id)
            if job_id in retry_requested:
                retry_requested.discard(job_id)
                job = store.job(job_id)
                if job and queue_retry(job):
                    schedule(job_id)
                else:
                    interactive_retries.discard(job_id)
                    verify_retries.discard(job_id)


def queue_retry(job: dict) -> bool:
    report = job.get("crawl_report") or {}
    rescan = (job["engine"] == "bilibili_api" and report.get("roots_end")
              and report.get("displayed_gap") not in (None, 0) and not report.get("error_kind"))
    return store.requeue(job["id"], rescan=bool(rescan))


def schedule(job_id: str):
    with lock:
        if job_id not in scheduled:
            scheduled.add(job_id)
            pool.submit(execute, job_id)


class Start(BaseModel):
    url: str = Field(min_length=5, max_length=5000)
    owner: str = Field(max_length=200)
    interactive: bool = False


class Cookies(BaseModel):
    content: str = Field(max_length=200000)
    expires_at: float | None = Field(default=None, gt=0)


class CredentialReplica(BaseModel):
    content: str | None = Field(max_length=260_000, repr=False)
    expires_at: float | None = Field(gt=0, allow_inf_nan=False)
    verified_at: float | None = Field(gt=0, allow_inf_nan=False)
    revision: str = Field(min_length=1, max_length=128)
    updated_at: float = Field(gt=0, allow_inf_nan=False)
    status: Literal["active", "revoked", "expired"]


class BrowserImport(BaseModel):
    owner: str = Field(max_length=200)
    snapshot: dict


@app.get("/health")
def health():
    return {"status": "ok", "platforms": PLATFORMS, "runtime": runtime_status(), "account_cookies": True,
            "credential_database": True, "platform_credential_sync": 1}


@app.get("/platforms")
def platforms(owner: str = ""):
    try:
        credential_owner = service_owner(owner)
    except ValueError:
        raise HTTPException(400, "评论服务账号标识无效。") from None
    credentials = CredentialStore(STATE / "comments.db")
    rows = []
    for platform, name in PLATFORMS.items():
        row = {"id": platform, "name": name}
        meta = credentials.public(credential_owner, platform) if platform in REPLICA_PLATFORMS else {}
        if meta.get("stored"):
            row.update(cookies_configured=meta["status"] == "active", authorization_status=meta["status"],
                       expires_at=meta["expires_at"], verified_at=meta["verified_at"], storage="database")
        else:
            row["cookies_configured"] = cookie_path(STATE, platform, owner).exists()
        rows.append(row)
    return rows


@app.put("/platforms/{platform}/credential")
def apply_credential(platform: str, payload: CredentialReplica, owner: str = ""):
    if platform not in REPLICA_PLATFORMS:
        raise HTTPException(404)
    try:
        return CredentialStore(STATE / "comments.db").apply_replica(
            service_owner(owner), platform, content=payload.content, expires_at=payload.expires_at,
            verified_at=payload.verified_at, revision=payload.revision, updated_at=payload.updated_at,
            status=payload.status,
        )
    except CredentialConflict:
        raise HTTPException(409, "评论服务已收到更新的授权版本。") from None
    except ValueError:
        raise HTTPException(400, "平台授权请求格式无效。") from None
    except (CredentialError, OSError, sqlite3.Error):
        raise HTTPException(503, "评论服务暂时无法同步平台授权。") from None


@app.put("/platforms/{platform}/cookies")
def save_cookies(platform: str, payload: Cookies, owner: str = ""):
    if platform not in PLATFORMS:
        raise HTTPException(404)
    text = payload.content.strip()
    expires_at = payload.expires_at
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "cookies" in data:
                data = data["cookies"]
            if isinstance(data, dict):
                text = "; ".join(f"{k}={v}" for k, v in data.items())
            else:
                domain = {"dy": "douyin.com", "ks": "kuaishou.com", "bili": "bilibili.com", "xhs": "xiaohongshu.com"}[platform]
                text = "; ".join(f"{r['name']}={r['value']}" for r in data if isinstance(r, dict) and r.get("name") and (not r.get("domain") or str(r["domain"]).lstrip(".") == domain or str(r["domain"]).endswith("." + domain)))
                if platform == "dy" and expires_at is None:
                    expires_at = cookie_expiry(data)
        except (ValueError, KeyError, TypeError):
            raise HTTPException(400, "Cookies JSON 格式无效。")
    elif "\t" in text:
        domain = {"dy": "douyin.com", "ks": "kuaishou.com", "bili": "bilibili.com", "xhs": "xiaohongshu.com"}[platform]
        rows = [line.removeprefix("#HttpOnly_").split("\t") for line in text.splitlines() if not line.startswith("#") or line.startswith("#HttpOnly_")]
        text = "; ".join(f"{r[5]}={r[6]}" for r in rows if len(r) >= 7 and (r[0].lstrip(".") == domain or r[0].endswith("." + domain)))
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if not text or "=" not in text or any(c in text for c in ("\r", "\n", "\x00")):
        raise HTTPException(400, "请导入 Cookie 请求头、Netscape 文件或浏览器导出的 JSON。")
    if platform in REPLICA_PLATFORMS:
        try:
            CredentialStore(STATE / "comments.db").save(
                service_owner(owner), platform, text, expires_at=expires_at, protect_replica=True,
            )
        except CredentialConflict:
            raise HTTPException(409, "请在平台 Cookies 授权页管理此授权。") from None
        except ValueError:
            raise HTTPException(400, "评论服务账号标识无效。") from None
        except (CredentialError, OSError, sqlite3.Error):
            raise HTTPException(503, "评论服务暂时无法保存平台授权。") from None
        return {"saved": True, "storage": "database"}
    path = cookie_path(STATE, platform, owner)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp-" + secrets.token_hex(8))
    temporary.touch(mode=0o600)
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
    return {"saved": True}


@app.delete("/platforms/{platform}/cookies")
def delete_cookies(platform: str, owner: str = ""):
    if platform not in PLATFORMS:
        raise HTTPException(404)
    if platform in REPLICA_PLATFORMS:
        try:
            CredentialStore(STATE / "comments.db").revoke(service_owner(owner), platform, protect_replica=True)
        except CredentialConflict:
            raise HTTPException(409, "请在平台 Cookies 授权页管理此授权。") from None
        except ValueError:
            raise HTTPException(400, "评论服务账号标识无效。") from None
        except (CredentialError, OSError, sqlite3.Error):
            raise HTTPException(503, "评论服务暂时无法撤销平台授权。") from None
    else:
        cookie_path(STATE, platform, owner).unlink(missing_ok=True)
    return {"deleted": True}


@app.post("/jobs", status_code=202)
def start(payload: Start):
    try:
        job = store.create(payload.owner, payload.url, engine=engine_for_platform(platform_for_url(payload.url)))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with lock:
        if payload.interactive and sys.platform == "win32" and job["platform"] == "dy":
            interactive_retries.add(job["id"])
        schedule(job["id"])
    return job


@app.get("/jobs")
def jobs(owner: str):
    return store.list_jobs(owner)


@app.post("/jobs/import-browser", status_code=201)
def import_browser(payload: BrowserImport):
    from crawler_service.browser_import import import_capture

    try:
        return import_capture(store, payload.owner, payload.snapshot)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(400, "采集文件格式或校验数据无效，请选择 snapshot.json。") from exc


@app.get("/jobs/{job_id}")
def get_job(job_id: str, owner: str):
    with lock:
        job = owned(job_id, owner)
        job["retry_pending"] = job_id in retry_requested
    if (job["platform"] == "dy" and job["status"] in {"blocked", "partial"}
            and job["message"].startswith("抖音人机验证窗口加载抖音页面超时")):
        job["message"] = "抖音作品页加载失败，页面响应超时。授权和已有评论已保留。"
    if mv.eligible(job):
        job["verification_supported"] = verification_supported()
    if job_id in views and job["status"] == "running" and job["message"] == mv.WAITING:
        job["verification_active"] = True
    return job


@app.post("/jobs/{job_id}/verification/view")
def verification_view(job_id: str, owner: str, payload: mv.ViewRequest):
    with lock:
        job = owned(job_id, owner)
        channel = views.get(job_id)
        if (not channel or job["platform"] != "dy" or job["status"] != "running"
                or job["message"] != mv.WAITING):
            raise HTTPException(409, "验证页未打开或已关闭。")
    return channel.call(payload.model_dump(exclude_none=True))


@app.post("/jobs/{job_id}/retry", status_code=202)
def retry(job_id: str, owner: str, interactive: bool = False, verify: bool = False):
    with lock:
        job = owned(job_id, owner)
        if job.get("source") == "local-browser":
            raise HTTPException(400, "本机采集任务请在本机续抓后重新导入 snapshot.json。")
        if verify:
            if not verification_supported() or interactive or not mv.eligible(job):
                raise HTTPException(409, "此任务当前无法打开抖音验证页，请刷新任务。")
            verify_retries.add(job_id)
        if job["status"] in {"queued", "running", "completed"}:
            job["retry_pending"] = job_id in retry_requested
            return job
        if (interactive and sys.platform == "win32" and job["platform"] == "dy"
                and job["status"] in {"blocked", "partial"}
                and (job["message"] or "").startswith(("抖音要求人机验证", "抖音人机验证未完成",
                                                        "抖音人机验证窗口", *mv.LEGACY_BROWSER_ERRORS, mv.PAGE_FAILED))):
            interactive_retries.add(job_id)
        if job_id in executing:
            retry_requested.add(job_id)
            store.status(job_id, job["status"], "已登记继续请求，等待前一抓取进程退出后重新入队。", expected=(job["status"],))
        elif queue_retry(job):
            if job_id not in scheduled:
                schedule(job_id)
        else:
            interactive_retries.discard(job_id)
            verify_retries.discard(job_id)
        job = owned(job_id, owner)
        job["retry_pending"] = job_id in retry_requested
        return job


@app.post("/jobs/{job_id}/cancel")
def cancel(job_id: str, owner: str):
    with lock:
        owned(job_id, owner)
        retry_requested.discard(job_id)
        interactive_retries.discard(job_id)
        verify_retries.discard(job_id)
        store.status(job_id, "cancelled", "已停止，已保存的评论仍可浏览和导出。")
        process = processes.get(job_id)
        if process and process.poll() is None:
            stop_process(process)
    return owned(job_id, owner)


@app.get("/jobs/{job_id}/comments")
def comments(job_id: str, owner: str, offset: int = 0, limit: int = 100,
             sort: CommentSort = "collected", scope: CommentScope = "all",
             root_id: str | None = Query(default=None, min_length=1, max_length=200),
             top: int | None = Query(default=None, ge=1, le=1000),
             comment_id: str | None = Query(default=None, min_length=1, max_length=200)):
    job = owned(job_id, owner)
    matched = store.comment_count(job_id, scope=scope, root_id=root_id, comment_id=comment_id)
    return {"items": store.comments(job_id, max(0, offset), max(1, min(limit, 200)), sort=sort,
                                    scope=scope, root_id=root_id, top=top, comment_id=comment_id),
            "total": min(matched, top) if top is not None else matched,
            "matched_total": matched, "job_total": job["total"]}


@app.get("/jobs/{job_id}/export")
def export(job_id: str, owner: str, sort: CommentSort = "collected", scope: CommentScope = "all",
           root_id: str | None = Query(default=None, min_length=1, max_length=200),
           top: int | None = Query(default=None, ge=1, le=1000), format: ExportFormat = "jsonl"):
    job = owned(job_id, owner)

    def lines():
        offset = 0
        while rows := store.comments(job_id, offset, 500, sort=sort, scope=scope, root_id=root_id, top=top):
            yield from rows
            offset += len(rows)

    return export_response(job, lines(), format)
