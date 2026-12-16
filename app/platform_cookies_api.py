"""Manual, account-scoped platform authorization and comment-service replication."""
from __future__ import annotations

from threading import RLock
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool

from app import account_auth, comment_login_api, comments_api
from app.config import Settings, settings
from app.cookies import PLATFORM_COOKIE_DOMAINS, ExpiredPlatformCookies, normalize_platform_netscape, platform_cookie_expiry
from app.platform_cookie_verification import PlatformVerificationError, verify_platform_cookie
from app.platform_popup_login import local_popup_capabilities, popup_login_manager
from crawler_service.credentials import CredentialConflict, CredentialError, CredentialStore, service_owner


COMMENT_PLATFORMS = frozenset({"ks", "dy", "bili"})
_WRITES = tuple(RLock() for _ in range(32))
_UNSET = object()
_MAX_BODY = 260_000
_PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def private(request):
            try:
                response = await handle(request)
            except HTTPException as exc:
                raise HTTPException(exc.status_code, exc.detail, {**(exc.headers or {}), **_PRIVATE_HEADERS}) from None
            response.headers.update(_PRIVATE_HEADERS)
            return response

        return private


router = APIRouter(prefix="/cookies/platforms", route_class=PrivateRoute)


class CookiePaste(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content: SecretStr


def credential_owner(config: Settings) -> str:
    """Use the signed job's account and the existing administrator/local boundary."""
    return account_auth.account_owner() or (f"admin:{config.auth_username}" if config.auth_password_hash else "local")


def _lock(owner, platform):
    return _WRITES[hash((owner, platform)) % len(_WRITES)]


def https_entry_url(request: Request, origin: str | None) -> str | None:
    if not origin or request.url.scheme != "http" or not comment_login_api.local_request(request):
        return None
    try:
        target = urlsplit(origin)
        port = target.port
    except ValueError:
        return None
    if (target.scheme != "https" or target.hostname not in {"localhost", "127.0.0.1", "::1"}
            or target.username is not None or target.path not in {"", "/"} or target.query
            or target.fragment or port == 0):
        return None
    return f"https://{target.netloc}/#cookies"


def _owner(request, response, *, mutation=False):
    if request.url.scheme != "https":
        raise HTTPException(403, "请通过 HTTPS 页面管理平台 Cookies。")
    owner = comment_login_api.guard(request, response, mutation=mutation)
    if owner == "local" and not comment_login_api.local_request(request):
        raise HTTPException(401, "请先登录 VideoInsight 账号。")
    return owner


def _checked_platform(platform):
    if platform not in PLATFORM_COOKIE_DOMAINS:
        raise HTTPException(404, "该平台不支持此授权入口。")


def _metadata(platform, record):
    status = record["status"]
    if status in {"active", "pending_sync"} and record["verified_at"] is None:
        status = "unverified"
    return {
        "platform": platform, "status": status, "verified_at": record["verified_at"],
        "expires_at": record["expires_at"], "updated_at": record.get("updated_at"),
        "sync_pending": record["sync_pending"],
    }


def sync_comment_credential(vault, config, owner, platform):
    """Replicate the current pending revision, including revocations, over the private worker API."""
    with _lock(owner, platform):
        record = vault.public(owner, platform)
        if platform not in COMMENT_PLATFORMS or not record["managed"] or not record["sync_pending"]:
            return record
        health = comments_api.service_request("GET", "/health", config=config)
        if health.get("account_cookies") is not True or health.get("platform_credential_sync") != 1:
            raise HTTPException(503, "评论服务尚未支持加密授权同步。")
        saved = vault.load(owner, platform)
        status = "active" if saved else record["status"]
        if status not in {"active", "expired", "revoked"} or (saved and saved["revision"] != record["revision"]):
            raise HTTPException(409, "授权已更新，请重新同步。")
        result = comments_api.service_request(
            "PUT", f"/platforms/{platform}/credential", config=config, params={"owner": service_owner(owner)},
            json={"status": status, "content": saved["content"] if saved else None, "revision": record["revision"],
                  "updated_at": record["updated_at"], "expires_at": record["expires_at"], "verified_at": record["verified_at"]},
        )
        if result.get("revision") != record["revision"]:
            raise HTTPException(503, "评论服务未确认授权版本。")
        vault.finish_sync(owner, platform, record["revision"])
        return vault.public(owner, platform)


def _sync_if_available(vault, owner, platform):
    try:
        return sync_comment_credential(vault, settings, owner, platform)
    except (HTTPException, CredentialError):
        return vault.public(owner, platform)


def verify_netscape_candidate(platform: str, content: str) -> tuple[str, float, int | None]:
    """Normalize and probe candidate Netscape text against the real platform."""
    try:
        text = normalize_platform_netscape(content, platform)
    except ExpiredPlatformCookies as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        verify_platform_cookie(platform, text)
    except PlatformVerificationError as exc:
        status = {"invalid": 422, "blocked": 429, "network": 503, "unavailable": 503}.get(exc.kind, 503)
        raise HTTPException(status, str(exc)) from None

    validated_at = time.time()
    expires_at = platform_cookie_expiry(text, platform)
    if expires_at is not None and expires_at <= validated_at:
        raise HTTPException(422, "Cookie 已在验证期间过期，请重新导出。")
    return text, validated_at, expires_at


def save_verified_netscape(
    owner: str,
    platform: str,
    text: str,
    *,
    validated_at: float,
    expires_at: int | None,
    validate_owner=None,
    expected_revision=_UNSET,
    sync_comments: bool = True,
) -> dict:
    vault = CredentialStore(settings.db_path)
    needs_sync = platform in COMMENT_PLATFORMS
    try:
        with _lock(owner, platform):
            if validate_owner is not None and not validate_owner():
                raise HTTPException(401, "网站登录已变更，请重新登录。")
            save_kwargs = {
                "expires_at": expires_at,
                "verified_at": validated_at,
                "status": "pending_sync" if needs_sync else "active",
                "sync_pending": needs_sync,
            }
            if expected_revision is not _UNSET:
                save_kwargs["expected_revision"] = expected_revision
            vault.save(owner, platform, text, **save_kwargs)
            record = _sync_if_available(vault, owner, platform) if sync_comments else vault.public(owner, platform)
            return _metadata(platform, record)
    except CredentialConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except CredentialError:
        raise HTTPException(503, "授权加密存储暂时不可用，请稍后重试。") from None


def _verify_and_save(request, owner, platform, content):
    try:
        normalize_platform_netscape(content, platform)
    except ExpiredPlatformCookies as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    account_auth._check_rate_limit(request, "platform-cookie-" + platform)
    vault = CredentialStore(settings.db_path)
    previous = vault.public(owner, platform)
    text, validated_at, expires_at = verify_netscape_candidate(platform, content)
    return save_verified_netscape(
        owner,
        platform,
        text,
        validated_at=validated_at,
        expires_at=expires_at,
        validate_owner=lambda: comment_login_api.identity(request) == owner,
        expected_revision=previous["revision"],
    )


def _popup_capabilities_payload(request: Request) -> dict[str, object]:
    from app import local_login

    local_caps = local_popup_capabilities(request)
    helper_caps = local_login.capabilities(request, settings)
    return {
        **local_caps,
        "helper_available": bool(helper_caps.get("available")),
        "helper_download_url": helper_caps.get("download_url"),
        "helper_username": helper_caps.get("username"),
    }


@router.get("")
def status(request: Request, response: Response):
    owner = _owner(request, response)
    vault = CredentialStore(settings.db_path)
    return {
        "platforms": [_metadata(platform, vault.public(owner, platform)) for platform in PLATFORM_COOKIE_DOMAINS],
        "popup_login": _popup_capabilities_payload(request),
    }


@router.post("/{platform}/popup/start")
def start_popup(platform: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    caps = local_popup_capabilities(request)
    if not caps["local_available"]:
        reason = caps["local_reason"]
        if reason == "remote":
            raise HTTPException(403, "当前为远程访问，无法在服务端弹出窗口，请使用本机登录助手或手动粘贴。")
        raise HTTPException(503, str(reason or "当前环境暂不支持本机弹窗登录。"))
    account_auth._check_rate_limit(request, "platform-popup-" + platform)
    vault = CredentialStore(settings.db_path)
    initial_revision = vault.public(owner, platform)["revision"]

    def validate() -> bool:
        try:
            return comment_login_api.identity(request) == owner
        except HTTPException:
            return False

    def save_captured(netscape_text: str, still_valid) -> dict:
        text, validated_at, expires_at = verify_netscape_candidate(platform, netscape_text)
        return save_verified_netscape(
            owner,
            platform,
            text,
            validated_at=validated_at,
            expires_at=expires_at,
            validate_owner=still_valid,
            expected_revision=initial_revision,
        )

    return popup_login_manager.start(
        owner,
        platform,
        home=settings.db_path.parent / "platform-popup",
        validate=validate,
        save_captured=save_captured,
    )


@router.get("/{platform}/popup/{session_id}")
def popup_status(platform: str, session_id: str, request: Request, response: Response):
    owner = _owner(request, response)
    _checked_platform(platform)
    return popup_login_manager.status(session_id, owner, platform)


@router.post("/{platform}/popup/{session_id}/finish")
def popup_finish(platform: str, session_id: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    return popup_login_manager.finish(session_id, owner, platform)


@router.delete("/{platform}/popup/{session_id}")
def popup_cancel(platform: str, session_id: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    return popup_login_manager.cancel(session_id, owner, platform)


@router.post("/{platform}/verify")
async def verify(platform: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, "导出的 Cookie 文本太长。")
        body.extend(chunk)
    try:
        candidate = CookiePaste.model_validate_json(body).content.get_secret_value()
    except ValidationError:
        raise HTTPException(400, "请仅提交所选平台的 Netscape Cookie 文本。") from None
    if len(candidate) > 200_000:
        raise HTTPException(413, "导出的 Cookie 文本太长。")
    return await run_in_threadpool(_verify_and_save, request, owner, platform, candidate)


@router.delete("/{platform}")
def clear(platform: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    popup_login_manager.cancel_for_owner(owner, platform)
    vault = CredentialStore(settings.db_path)
    from app import local_login
    with _lock(owner, platform):
        local_login._store(settings.db_path).invalidate_platform(owner, platform)
        vault.revoke(owner, platform, managed=True, sync_pending=platform in COMMENT_PLATFORMS)
        return _metadata(platform, _sync_if_available(vault, owner, platform))


@router.post("/{platform}/sync")
def sync(platform: str, request: Request, response: Response):
    owner = _owner(request, response, mutation=True)
    _checked_platform(platform)
    account_auth._check_rate_limit(request, "platform-cookie-sync-" + platform)
    return _metadata(platform, _sync_if_available(CredentialStore(settings.db_path), owner, platform))
