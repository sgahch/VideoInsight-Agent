"""Account-bound comment authorization through local or server browsers."""
from ipaddress import ip_address

from fastapi import APIRouter, HTTPException, Request, Response

from app import account_auth
from app.comment_login import login_manager
from app.config import settings
from crawler_service.credentials import CredentialStore
from local_helper.core import browser_launch_issue

router = APIRouter(prefix="/comment-api/login/douyin")
bilibili_router = APIRouter(prefix="/comment-api/login/bilibili")


def identity(request):
    account = account_auth.session_account(request)
    if account:
        return account_auth.account_identity(account)
    if account_auth.login_required():
        raise HTTPException(401, "请先登录网站账号，再扫码授权。")
    return "local"


def local_request(request):
    def loopback(host):
        try:
            return ip_address(host).is_loopback
        except ValueError:
            return host == "localhost"
    # Check the actual peer as well as Host; forwarded client IPs are insufficient.
    return bool(request.client and loopback(request.client.host) and loopback(request.url.hostname or "")
                and not request.headers.get("x-forwarded-for") and not request.headers.get("x-real-ip"))


def guard(request, response, *, mutation=False):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if mutation:
        account_auth._check_origin(request)
    return identity(request)


def availability(request):
    local = local_request(request)
    issue = browser_launch_issue() if local else None
    return {"available": local and issue is None, "message": issue}


def require_launch_environment(request):
    if not local_request(request):
        raise HTTPException(403, "请在运行服务的电脑上，通过 localhost 或 127.0.0.1 打开页面后扫码。")
    issue = browser_launch_issue()
    if issue:
        raise HTTPException(503, issue)


def remote_douyin_browser(request):
    if (request.url.scheme == "https" and account_auth.login_required()
            and settings.cookie_login_mode.strip().lower() in {"auto", "remote"}):
        return settings.cookie_qr_browser_url
    return None


def shared_platform_login_mode(request):
    if not (settings.comment_crawler_url and settings.comment_crawler_token):
        return None
    if remote_douyin_browser(request):
        return "remote"
    if settings.cookie_login_mode.strip().lower() in {"auto", "desktop"} and availability(request)["available"]:
        return "desktop"
    return None


def qr_payload(request, session, *, allow_remote=False):
    if session and not local_request(request) and not (allow_remote and session.get("browser_mode") == "remote"):
        return {key: value for key, value in session.items() if key != "qr_image_url"}
    return session


def sync_callback(owner, *, check_health=False):
    from app import comments_api
    config = settings
    params = {"owner": owner} if owner.startswith("account:") else {}
    def sync(content, expires):
        if check_health:
            _health_gate()
        comments_api.service_request("PUT", "/platforms/dy/cookies", config=config,
                                    params=params, json={"content": content, "expires_at": expires})
    return sync


def bili_sync_callback(owner):
    """B站登录态直接写入评论服务的账号 cookie 文件，主应用不再留副本。"""
    from app import comments_api
    params = {"owner": owner} if owner.startswith("account:") else {}
    def sync(content, expires):
        comments_api.service_request("PUT", "/platforms/bili/cookies", config=settings,
                                    params=params, json={"content": content, "expires_at": None})
    return sync


def _health_gate() -> None:
    from app import comments_api
    health = comments_api.service_request("GET", "/health", config=settings)
    if health.get("account_cookies") is not True or health.get("credential_database") is not True:
        raise HTTPException(503, "评论服务尚未支持账号数据库授权，请更新并重启本机评论服务。")


@router.get("")
def current(request: Request, response: Response):
    owner = guard(request, response)
    remote = bool(remote_douyin_browser(request))
    available = {"available": True, "message": None} if remote else availability(request)
    return {**available, "credential": CredentialStore(settings.db_path).public(owner, "dy"),
            "session": qr_payload(request, login_manager.latest(owner, "dy"), allow_remote=remote)}


def start_douyin_login(request: Request, response: Response, *, for_video=False):
    owner = guard(request, response, mutation=True)
    remote_url = remote_douyin_browser(request)
    if not remote_url:
        require_launch_environment(request)
    if not for_video:
        _health_gate()
    def validate():
        # Revalidate the original signed session, including revocation/password changes.
        try:
            return identity(request) == owner
        except HTTPException:
            return False

    session = login_manager.start(owner, CredentialStore(settings.db_path), sync_callback(owner, check_health=for_video),
                                  validate, platform="dy", remote_browser_url=remote_url)
    return qr_payload(request, session, allow_remote=bool(remote_url))


@router.post("/start")
def start(request: Request, response: Response):
    return start_douyin_login(request, response)


@router.post("/sync")
def sync(request: Request, response: Response):
    owner = guard(request, response, mutation=True)
    return login_manager.sync(owner, CredentialStore(settings.db_path), sync_callback(owner, check_health=True))


@router.get("/{session_id}/status")
def status(session_id: str, request: Request, response: Response):
    session = login_manager.status(session_id, guard(request, response))
    return qr_payload(request, session, allow_remote=bool(remote_douyin_browser(request)))


@router.delete("/{session_id}")
def cancel(session_id: str, request: Request, response: Response):
    return login_manager.cancel(session_id, guard(request, response, mutation=True))


@bilibili_router.get("")
def bili_current(request: Request, response: Response):
    owner = guard(request, response)
    configured = False
    try:
        from app import comments_api
        params = {"owner": owner} if owner.startswith("account:") else {}
        rows = comments_api.service_request("GET", "/platforms", config=settings, params=params)
        configured = bool(next((row for row in rows if row.get("id") == "bili"), {}).get("cookies_configured"))
    except Exception:
        configured = False
    return {**availability(request), "credential": {"configured": configured},
            "session": qr_payload(request, login_manager.latest(owner, "bili"))}


@bilibili_router.post("/start")
def bili_start(request: Request, response: Response):
    owner = guard(request, response, mutation=True)
    require_launch_environment(request)
    _health_gate()
    def validate():
        try:
            return identity(request) == owner
        except HTTPException:
            return False
    # B站虽然不落主库凭据，仍传入 CredentialStore：浏览器临时目录按
    # db_path 的上级目录（应用数据目录）解析，避免 LOCALAPPDATA 助手目录
    # 不可写时登录窗口永远打不开。
    return login_manager.start(owner, CredentialStore(settings.db_path), bili_sync_callback(owner), validate, platform="bili")


@bilibili_router.get("/{session_id}/status")
def bili_status(session_id: str, request: Request, response: Response):
    return qr_payload(request, login_manager.status(session_id, guard(request, response)))


@bilibili_router.delete("/{session_id}")
def bili_cancel(session_id: str, request: Request, response: Response):
    return login_manager.cancel(session_id, guard(request, response, mutation=True))
