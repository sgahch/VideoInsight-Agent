from __future__ import annotations

import ssl
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import Settings, settings
from app.account_auth import _check_origin, account_owner, task_account_scope
from app.media_urls import canonical_media_url
from app.security import admin_task_owner
from app.url_safety import UnsafeURL
from crawler_service import manual_verification as mv
from crawler_service.exports import ExportFormat, MEDIA_TYPES

CommentSort = Literal["collected", "likes", "newest"]
CommentScope = Literal["all", "roots", "replies"]

router = APIRouter()


@lru_cache(maxsize=1)
def service_tls_context() -> ssl.SSLContext:
    # Loading a trust store per poll is costly on Windows; verification stays enabled.
    return ssl.create_default_context()


def service_request(method: str, path: str, *, config: Settings | None = None, **kwargs):
    config = config or settings
    if not config.comment_crawler_url or not config.comment_crawler_token:
        raise HTTPException(503, "评论抓取服务尚未配置。")
    try:
        response = httpx.request(method, config.comment_crawler_url.rstrip("/") + path, headers={"Authorization": f"Bearer {config.comment_crawler_token}"}, timeout=20, trust_env=False, verify=service_tls_context(), **kwargs)
        if response.status_code >= 400:
            data = response.json()
            raise HTTPException(response.status_code, data.get("detail", "评论服务请求失败。"))
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "评论服务暂时不可用，请稍后重试。")


def private_service_params(config: Settings | None = None) -> dict:
    if not account_owner():
        return {}
    health = service_request("GET", "/health", config=config)
    if health.get("account_cookies") is not True:
        raise HTTPException(503, "评论服务尚未启用账号独立授权，已阻止使用共享 Cookies，请联系管理员升级。")
    return {"params": {"owner": account_owner()}}


def prepare_account_cookies(config: Settings, platform: str | None = "dy") -> None:
    params = private_service_params(config)
    from app.platform_cookies_api import COMMENT_PLATFORMS, credential_owner, sync_comment_credential
    from crawler_service.credentials import CredentialStore
    if platform not in COMMENT_PLATFORMS:
        return
    identity = credential_owner(config)
    vault = CredentialStore(config.db_path)
    credential = vault.public(identity, platform)
    if credential["managed"]:
        sync_comment_credential(vault, config, identity, platform)
        return
    if platform != "dy":
        return
    if credential["stored"]:
        if credential["status"] == "revoked":
            # A previous clear may have reached only the main DB while the service was offline.
            service_request("DELETE", "/platforms/dy/cookies", config=config, **params)
        return
    from app.adapters.downloader import cookie_storage_path
    from app.cookies import cookie_logout_path

    if cookie_logout_path(cookie_storage_path(config)).exists():
        service_request("DELETE", "/platforms/dy/cookies", config=config, **params)
        return
    if not params:
        return
    from app.adapters.downloader import resolve_cookies_file
    from app.cookies import summarize_cookie_file

    path = resolve_cookies_file(config)
    if path and summarize_cookie_file(path)["has_login_cookie"]:
        service_request("PUT", "/platforms/dy/cookies", config=config,
                        json={"content": path.read_text(encoding="utf-8")}, **params)


def can_auto_interactive_douyin(request: Request, config: Settings = settings) -> bool:
    from app import comment_login_api
    from local_helper.core import browser_launch_issue

    return bool(
        sys.platform == "win32"
        and comment_login_api.local_request(request)
        and "x-forwarded-for" not in request.headers and "x-real-ip" not in request.headers
        and urlsplit(config.comment_crawler_url or "").hostname in {"127.0.0.1", "::1", "localhost"}
        and browser_launch_issue() is None
    )


def start_for_analysis(url: str, client_id: str | None, config: Settings, *, interactive: bool = False):
    from app.cookies import cookie_platform_for_media
    with task_account_scope(client_id):
        if account_owner():
            try:
                url = canonical_media_url(url, resolve_short=True)
            except (UnsafeURL, httpx.HTTPError) as exc:
                raise HTTPException(400, f"评论链接无法安全解析：{exc}") from exc
        prepare_account_cookies(config, cookie_platform_for_media(url))
    payload = {"url": url, "owner": client_id or ""}
    if (interactive and cookie_platform_for_media(url) == "dy"
            and urlsplit(config.comment_crawler_url or "").hostname in {"127.0.0.1", "::1", "localhost"}):
        payload["interactive"] = True
    return service_request("POST", "/jobs", config=config, json=payload)


def owner(request: Request) -> str:
    from app.account_auth import ACCOUNT_OWNER_PREFIX, account_owner

    if account_owner():
        return account_owner()
    value = (request.headers.get("x-client-id") or request.cookies.get("videoinsight_client_id") or "").strip()[:200]
    if value.startswith(ACCOUNT_OWNER_PREFIX):
        raise HTTPException(403, "任务账号身份不能通过客户端指定。")
    return value


@router.get("/comments", include_in_schema=False)
def comments_page():
    return FileResponse(Path(__file__).resolve().parent.parent / "web" / "comments.html")


@router.get("/comment-api/platforms")
def platforms():
    return service_request("GET", "/platforms", **private_service_params())


@router.get("/comment-api/health")
def health():
    return service_request("GET", "/health")


class CookieInput(BaseModel):
    content: str = Field(max_length=200000)


@router.put("/comment-api/platforms/{platform}/cookies")
def cookies(platform: str, payload: CookieInput, request: Request):
    if platform not in {"dy", "ks", "bili", "xhs"}:
        raise HTTPException(404)
    if platform == "dy":
        from app.comment_login_api import identity
        from app.comment_login import login_manager
        from app.account_auth import _check_origin
        from crawler_service.credentials import CredentialStore
        _check_origin(request)
        account = identity(request)
        with login_manager.invalidating(account):
            if CredentialStore(settings.db_path).public(account, platform)["managed"]:
                raise HTTPException(409, "请在平台 Cookies 授权页更新此授权。")
            result = service_request("PUT", f"/platforms/{platform}/cookies", json=payload.model_dump(), **private_service_params())
            CredentialStore(settings.db_path).save(account, "dy", payload.content)
            return result
    return service_request("PUT", f"/platforms/{platform}/cookies", json=payload.model_dump(), **private_service_params())


@router.delete("/comment-api/platforms/{platform}/cookies")
def delete_cookies(platform: str, request: Request):
    if platform not in {"dy", "ks", "bili", "xhs"}:
        raise HTTPException(404)
    if platform == "dy":
        from app.comment_login_api import identity
        from app.comment_login import login_manager
        from app.account_auth import _check_origin
        from crawler_service.credentials import CredentialStore
        _check_origin(request)
        account = identity(request)
        with login_manager.invalidating(account):
            if CredentialStore(settings.db_path).public(account, platform)["managed"]:
                raise HTTPException(409, "请在平台 Cookies 授权页清除该授权。")
            CredentialStore(settings.db_path).revoke(account, "dy")
            return service_request("DELETE", f"/platforms/{platform}/cookies", **private_service_params())
    return service_request("DELETE", f"/platforms/{platform}/cookies", **private_service_params())


class NewJob(BaseModel):
    url: str = Field(min_length=5, max_length=5000)


class BrowserImport(BaseModel):
    snapshot: dict


@router.post("/comment-api/import-browser", status_code=201)
def import_browser(payload: BrowserImport, request: Request):
    return service_request("POST", "/jobs/import-browser", json={"snapshot": payload.snapshot, "owner": owner(request)})


@router.post("/comment-api/jobs", status_code=202)
def new_job(payload: NewJob, request: Request):
    from app.link_parser import parse_share_text

    allow_interactive = can_auto_interactive_douyin(request, settings)
    if allow_interactive:
        _check_origin(request)
    parsed = parse_share_text(payload.url)
    if not parsed.url:
        raise HTTPException(400, parsed.note)
    return start_for_analysis(parsed.url, owner(request), settings, interactive=allow_interactive)


@router.get("/comment-api/jobs")
def jobs(request: Request):
    return service_request("GET", "/jobs", params={"owner": owner(request)})


def checked_id(job_id: str):
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise HTTPException(404)
    return job_id


def _job_owner(job_id: str, request: Request) -> str:
    task_id = request.query_params.get("task_id")
    admin_owner = admin_task_owner()
    if not task_id or not admin_owner:
        return owner(request)
    from app.main import _owned_task

    task = _owned_task(task_id, admin_owner)
    if not task or not task.result or task.result.diagnostics.get("comment_job_id") != job_id:
        raise HTTPException(404, "评论任务不存在。")
    return task.request.client_id or ""


def _viewer_allowed(request: Request, job_owner: str) -> bool:
    from app.account_auth import login_required
    if request.url.scheme != "https" or not login_required():
        return False
    # Middleware binds user-owned jobs to the signed-in account. Legacy
    # browser IDs only work inside an authenticated administrator session.
    if account_owner():
        return job_owner == account_owner()
    return bool(admin_task_owner() and job_owner and not job_owner.startswith("account:"))


def _require_viewer(request: Request, job_owner: str):
    if not request.headers.get("origin") or not _viewer_allowed(request, job_owner):
        raise HTTPException(403, "请在本站登录任务所属账号后验证。")
    _check_origin(request)


def _public_job(data: dict, request: Request) -> dict:
    if mv.eligible(data) or data.get("verification_active"):
        if _viewer_allowed(request, data.get("owner", "")):
            if mv.eligible(data) and data.get("verification_supported") is True:
                data["can_verify"] = True
                if mv.needs_work_page(data):
                    data["work_page_retry"] = True
                    if data.get("message", "").startswith(mv.LEGACY_BROWSER_ERRORS):
                        data["message"] = ("上次采集意外中断。" + mv.saved_count(data.get("total", 0))
                                           + "可从作品页继续，如出现验证画面请手动完成。")
                    elif "DataFetchError" in data.get("message", ""):
                        data["message"] = "上次请求未取得评论分页。可从原作品页继续，授权和已有评论会保留。"
                else:
                    data["message"] = mv.STOPPED if data.get("message") == mv.STOPPED else mv.REQUIRED
        else:
            data.pop("verification_active", None)
    if admin_task_owner() and request.query_params.get("task_id"):
        data.pop("owner", None)
    return data


@router.get("/comment-api/jobs/{job_id}")
def job(job_id: str, request: Request):
    path = f"/jobs/{checked_id(job_id)}"
    return _public_job(service_request("GET", path, params={"owner": _job_owner(job_id, request)}), request)


@router.post("/comment-api/jobs/{job_id}/verification/view")
def verification_view(job_id: str, request: Request, payload: mv.ViewRequest):
    path = f"/jobs/{checked_id(job_id)}/verification/view"
    identity = _job_owner(job_id, request)
    _require_viewer(request, identity)
    try:
        reply = service_request("POST", path, params={"owner": identity}, json=payload.model_dump(exclude_none=True))
    except HTTPException as exc:
        # A final poll can race the worker resuming after the user verifies.
        if exc.status_code != 409:
            raise
        reply = {"ended": True}
    return JSONResponse(reply, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/comment-api/jobs/{job_id}/{action}")
def action(job_id: str, action: str, request: Request):
    if action not in {"retry", "cancel", "verify"}:
        raise HTTPException(404)
    if admin_task_owner() and request.query_params.get("task_id"):
        _check_origin(request)
    path = f"/jobs/{checked_id(job_id)}"
    params = {"owner": _job_owner(job_id, request)}
    if action == "verify":
        _require_viewer(request, params["owner"])
    if action in {"retry", "verify"}:
        from app.comment_login_api import local_request
        from app.cookies import cookie_platform_for_media
        existing = service_request("GET", path, params=params.copy())
        if account_owner():
            try:
                safe_url = canonical_media_url(existing.get("url", ""), resolve_short=True)
            except (UnsafeURL, httpx.HTTPError) as exc:
                raise HTTPException(400, f"评论链接无法安全解析：{exc}") from exc
            if safe_url != existing.get("url"):
                raise HTTPException(400, "旧评论任务的链接需要更新，请使用作品的官方完整链接重新创建任务。")
        platform = existing.get("platform") or cookie_platform_for_media(existing.get("url", ""))
        worker_host = urlsplit(settings.comment_crawler_url or "").hostname
        if action == "verify":
            if not mv.eligible(existing) or existing.get("verification_supported") is not True:
                raise HTTPException(409, "当前任务没有可打开的抖音验证页，请刷新后重试。")
            params["verify"] = True
            action = "retry"
        elif platform == "dy" and worker_host in {"127.0.0.1", "::1", "localhost"} and local_request(request):
            _check_origin(request)
            params["interactive"] = True
        prepare_account_cookies(settings, platform)
    return _public_job(service_request("POST", f"{path}/{action}", params=params), request)


@router.get("/comment-api/jobs/{job_id}/comments")
def comments(job_id: str, request: Request, offset: int = 0, limit: int = 100,
             sort: CommentSort = "collected", scope: CommentScope = "all",
             root_id: str | None = Query(default=None, min_length=1, max_length=200),
             top: int | None = Query(default=None, ge=1, le=1000),
             comment_id: str | None = Query(default=None, min_length=1, max_length=200)):
    path = f"/jobs/{checked_id(job_id)}/comments"
    params = {"owner": _job_owner(job_id, request), "offset": max(0, offset), "limit": max(1, min(limit, 200)),
              "sort": sort, "scope": scope}
    if root_id is not None:
        params["root_id"] = root_id
    if top is not None:
        params["top"] = top
    if comment_id is not None:
        params["comment_id"] = comment_id
    return service_request("GET", path, params=params)


@router.get("/comment-api/jobs/{job_id}/export")
def export(job_id: str, request: Request, sort: CommentSort = "collected", scope: CommentScope = "all",
           root_id: str | None = Query(default=None, min_length=1, max_length=200),
           top: int | None = Query(default=None, ge=1, le=1000), format: ExportFormat = "jsonl"):
    checked_id(job_id)
    if not settings.comment_crawler_url or not settings.comment_crawler_token:
        raise HTTPException(503, "评论服务尚未配置。")
    params = {"owner": _job_owner(job_id, request), "sort": sort, "scope": scope}
    client = httpx.Client(timeout=60, trust_env=False, verify=service_tls_context())
    try:
        if root_id is not None:
            params["root_id"] = root_id
        if top is not None:
            params["top"] = top
        if format != "jsonl":
            params["format"] = format
        upstream = client.send(client.build_request("GET", settings.comment_crawler_url.rstrip("/") + f"/jobs/{job_id}/export", headers={"Authorization": f"Bearer {settings.comment_crawler_token}"}, params=params), stream=True)
        if upstream.status_code != 200:
            upstream.close()
            client.close()
            raise HTTPException(404, "评论任务不存在。")
        if format != "jsonl" and upstream.headers.get("content-type", "").split(";")[0] != MEDIA_TYPES[format]:
            upstream.close()
            client.close()
            raise HTTPException(503, "评论服务版本较旧，请重启更新后的本机评论服务再导出该格式。")
    except httpx.HTTPError:
        client.close()
        raise HTTPException(503, "评论服务暂时不可用。")

    def chunks():
        try:
            yield from upstream.iter_bytes()
        finally:
            upstream.close()
            client.close()

    return StreamingResponse(chunks(), media_type=MEDIA_TYPES[format], headers={
        "Content-Disposition": f'attachment; filename="comments-{job_id}.{format}"',
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
