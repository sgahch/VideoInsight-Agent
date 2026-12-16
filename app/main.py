from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager, nullcontext, suppress
from collections.abc import AsyncIterator, Iterable
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter
from typing import Annotated, Literal

import httpx
from fastapi import Cookie, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, UUID4

from app.cleanup import remove_task_artifacts, run_cleanup
from app.config import settings
from app.account_auth import ACCOUNT_OWNER_PREFIX, _check_origin, account_owner, login_required, router as account_router
from app.api_keys import current_api_key, router as api_keys_router
from app.mcp_server import create_mcp_router
from app import comments_api
from app.comments_api import private_service_params, router as comments_router, service_request
from app.adapters.asr import format_transcript
from app.adapters.bilibili import preview_bilibili_batch
from app.adapters.downloader import (
    YtDlpDownloader,
    _task_cookie_file,
    browser_cookie_fallback_allowed,
    cookie_storage_path,
    is_douyin_url,
    resolve_cookies_file,
    select_downloader,
    shared_douyin_cookie_text,
)
from app.adapters.llm import MockLlmAnalyzer, OpenAICompatibleAnalyzer
from app.browser_cookies import BrowserCookieError, capture_douyin_cookies, cookie_browser_capabilities, cookie_browser_status, start_cookie_browser
from app.cookies import summarize_cookie_file, summarize_cookie_text, write_normalized_cookie_file
from app.errors import VideoInsightError
from app.qr_login import QRLoginError, check_qr_login, start_qr_login
from app.remote_qr import RemoteQRLoginError, remote_qr_manager
from app.link_parser import parse_share_text
from app.local_login import cancel_for_account, capabilities as helper_capabilities, router as helper_router
from app.media_urls import canonical_media_url, media_hostname, media_platform
from app.url_safety import UnsafeURL
from app.schemas import (
    AnalysisMode,
    AnalysisResult,
    AnalyzeRequest,
    AnalyzeResponse,
    AuthSessionRequest,
    ChatRequest,
    ChatResponse,
    LlmTestRequest,
    ParseLinkRequest,
    TaskRecord,
    TaskStatus,
    TaskSummary,
)
from app.security import (
    AUTH_COOKIE_MAX_AGE,
    AUTH_COOKIE_NAME,
    admin_task_owner,
    auth_middleware,
    token_matches,
)
from app.task_store import task_store
from app.task_queue import PendingTask, TaskQueue, TaskQueueFull, TaskRunning, reconcile_interrupted_tasks
from app.workflow import _build_metadata, detect_platform, format_duration, run_analysis_task, run_file_analysis_task
from app.progress import get_snapshot
from app.streaming import STREAM_HEADERS, encode_event
from app.project_store import ProjectStore
from app.projects_api import create_projects_router
from app.study_api import create_study_router
from app.uploads import UploadInit, UploadOptions, UploadStore
from app.subtitles import MAX_SUBTITLE_BYTES, is_subtitle_file
from app.regeneration import PREFIX as REGENERATION_PREFIX, RegenerateRequest, RegenerationStore, run_regeneration_task
from app.retrieval import prepare_evidence, delete_index, citation_diagnostics
from app.llm_settings import LlmSettingsStore, ModelProfile, analyzer_for, credentials_for, model_catalog


LOGGER = logging.getLogger(__name__)

# 上传落盘的读写块大小。
UPLOAD_CHUNK_BYTES = 1 << 20
LINK_SUBMISSION_LOCKS = tuple(Lock() for _ in range(32))

# 长任务走专用有界线程池，不再用 BackgroundTasks 挤占请求处理线程池。
task_queue = TaskQueue(
    settings.max_concurrent_tasks,
    core_workers=settings.core_task_workers,
    queue_capacity=settings.task_queue_capacity,
)


def _client_id_from_header(x_client_id: str | None = None) -> str | None:
    """从请求头取客户端身份标识，去空白；空串视为未提供。"""
    key_rec = current_api_key()
    if key_rec is not None:
        return key_rec.request_client_id
    if account_owner():
        return account_owner()
    value = (x_client_id or "").strip()
    if value.startswith(ACCOUNT_OWNER_PREFIX):
        raise HTTPException(403, "任务账号身份不能通过客户端指定。")
    return value or None


CLIENT_COOKIE_NAME = "videoinsight_client_id"


def _task_owner_from_header(x_client_id: str | None = None) -> str | None:
    key_rec = current_api_key()
    if key_rec is not None:
        return key_rec.task_owner_id
    client_id = _client_id_from_header(x_client_id)
    return admin_task_owner() or client_id


def _task_owner_from_media_request(
    x_client_id: str | None,
    client_cookie: str | None,
) -> str | None:
    return _task_owner_from_header(x_client_id) or _task_owner_from_header(client_cookie)


def _owned_task(task_id: str, owner_id: str | None) -> TaskRecord | None:
    """Match stored ownership exactly, including for anonymous requests."""
    task = task_store.get(task_id)
    if task is None:
        return None
    if task.owner_id != owner_id:
        return None
    return task


def _redact_admin_browser_ids(tasks: Iterable[TaskRecord | TaskSummary]) -> None:
    if admin_task_owner():
        for task in tasks:
            task.request.client_id = None


def _resume_task(item: PendingTask) -> None:
    """按任务类型分派重新入队的工作（重启对账用）。"""
    if item.request.url.startswith(REGENERATION_PREFIX):
        task_queue.submit(item.task_id, task_store, run_regeneration_task,
                          item.task_id, item.request, task_store, settings)
    elif item.media_path is None:
        task_queue.submit(
            item.task_id, task_store, run_analysis_task, item.task_id, item.request, task_store
        )
    else:
        task_queue.submit(
            item.task_id,
            task_store,
            run_file_analysis_task,
            item.task_id,
            item.request,
            item.media_path,
            task_store,
        )


def _run_artifact_cleanup() -> None:
    """同步执行一次产物回收，失败只记日志——回收绝不能影响服务启动。"""
    try:
        UploadStore(settings).cleanup_expired()
        report = run_cleanup(task_store, settings)
    except Exception as exc:  # noqa: BLE001 - 回收是尽力而为的后台动作
        LOGGER.warning("产物回收失败，已跳过：%s", exc)
        return
    if report.dirs_removed or report.files_removed or report.tasks_removed:
        LOGGER.info(
            "产物回收完成：目录 %s 个、中间文件 %s 个、任务记录 %s 条、释放 %.1f MB",
            report.dirs_removed,
            report.files_removed,
            report.tasks_removed,
            report.megabytes_reclaimed,
        )
    for error in report.errors:
        LOGGER.warning("产物回收遗留错误：%s", error)


async def _periodic_cleanup() -> None:
    """按 cleanup_interval_hours 周期回收产物；<=0 表示关闭。"""
    interval_seconds = settings.cleanup_interval_hours * 3600
    if interval_seconds <= 0:
        return
    while True:
        await asyncio.sleep(interval_seconds)
        # 回收是阻塞 IO，丢到线程里跑，别卡住事件循环。
        await asyncio.to_thread(_run_artifact_cleanup)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.ensure_dirs()
    # 挂载事件循环异常处理器，屏蔽客户端断连噪音（WinError 10054）。
    _install_loop_exception_handler()
    # 启动时先对账一次：把上一次运行遗留的孤儿目录清掉，
    # 并把被杀死的进程留下的僵尸任务收敛掉（running → 失败，queued → 重新入队）。
    await asyncio.to_thread(_run_artifact_cleanup)
    report = await asyncio.to_thread(reconcile_interrupted_tasks, task_store, settings)
    async def resume_pending() -> None:
        for item in report.pending:
            while True:
                try:
                    _resume_task(item)
                    break
                except TaskQueueFull:
                    await asyncio.sleep(0.5)

    recovery_task = asyncio.create_task(resume_pending())
    cleanup_task = asyncio.create_task(_periodic_cleanup())
    try:
        yield
    finally:
        recovery_task.cancel()
        with suppress(asyncio.CancelledError):
            await recovery_task
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task
        await asyncio.to_thread(remote_qr_manager.shutdown)
        # 不等待：正在跑的下载/转写没法安全打断，留给进程退出处理。
        task_queue.shutdown(wait=False)


app = FastAPI(
    title="VideoInsight Agent",
    version="0.1.0",
    description="Phase 1 MVP for video link transcription and structured analysis.",
    lifespan=lifespan,
)


def _suppress_client_disconnects(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """屏蔽 Windows Proactor 事件循环里的客户端主动断连噪音。

    浏览器在拖动进度条、取消视频/音频流式下载时会直接重置 TCP 连接，Starlette
    的 FileResponse 流式发送随即触发 ConnectionResetError / BrokenPipeError。这些
    异常逃逸到 Proactor 的 `_call_connection_lost` 回调后，Python 3.13 会打印整段
    traceback，并在累积后导致 uvicorn 进程退出——但它们并非服务端错误。

    这里把它们降级为 debug 日志，避免污染输出、也避免进程被这类噪音拖垮。
    """
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        LOGGER.debug("Ignored client disconnect: %s", exc)
        return
    loop.default_exception_handler(context)


def _install_loop_exception_handler() -> None:
    """在事件循环上挂载断连抑制器（幂等，随主循环启动时调用）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.set_exception_handler(_suppress_client_disconnects)



@app.middleware("http")
async def persist_client_session(request: Request, call_next):
    admin_owner = admin_task_owner()
    if admin_owner:
        if request.method == "GET" and request.url.path == "/auth/me":
            # Promote the workspace's legacy browser identity before it loads history.
            # Its existing cookie and client header must agree.
            browser_id = request.cookies.get(CLIENT_COOKIE_NAME)
            if (browser_id and not browser_id.startswith(ACCOUNT_OWNER_PREFIX)
                    and browser_id == request.headers.get("x-client-id", "").strip()):
                await asyncio.to_thread(task_store.adopt_browser_tasks, browser_id, admin_owner)
        return await call_next(request)
    response = await call_next(request)
    if account_owner():
        return response
    if request.headers.get("x-client-id", "").strip().startswith(ACCOUNT_OWNER_PREFIX):
        return response
    client_id = _client_id_from_header(request.headers.get("x-client-id"))
    if client_id and request.cookies.get(CLIENT_COOKIE_NAME) != client_id:
        response.set_cookie(
            CLIENT_COOKIE_NAME,
            client_id,
            max_age=365 * 24 * 60 * 60,
            httponly=True,
            samesite="strict",
        )
    return response


# 放在 persist_client_session 之后注册 —— Starlette 里后注册的中间件在最外层，
# 因此鉴权会先于其他任何处理执行，未授权请求不会走到业务逻辑。
app.middleware("http")(auth_middleware)
app.include_router(account_router)
app.include_router(api_keys_router)
app.include_router(comments_router)
app.include_router(helper_router)

# 评论中心扫码登录路由必须直接挂到 app 上：FastAPI 0.141 的 include_router
# 是惰性嵌套（_IncludedRouter），二级嵌套不会被展开，导致 /comment-api/login/*
# 全部 404。不要改回在 comments_api 模块尾部嵌套 include。
from app import comment_login_api, platform_cookies_api
app.include_router(comment_login_api.router)
app.include_router(comment_login_api.bilibili_router)
app.include_router(platform_cookies_api.router)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"


def _cookie_storage_path() -> Path:
    """Keep the API endpoint aligned with the downloader's configured cookie path."""
    return cookie_storage_path(settings)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/", include_in_schema=False)
def web_app() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/view/{task_id}", include_in_schema=False)
def task_view(task_id: str) -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "mock_mode": settings.mock_mode,
        "asr_provider": settings.asr_provider,
        "asr_model": settings.asr_model,
        # 前端据此决定是否要求用户填访问令牌
        "auth_required": settings.auth_token is not None or login_required(),
        "login_required": login_required(),
        "tmp_dir": str(settings.tmp_dir),
        "results_dir": str(settings.results_dir),
        "media_dir": str(settings.media_dir),
        "cookies_file": bool(resolve_cookies_file(settings)),
        "cookies_from_browser": settings.ytdlp_cookies_from_browser if browser_cookie_fallback_allowed(settings) else None,
        # Report configuration only; platform access is checked by each crawl job.
        "comment_source": (
            "mediacrawler-service" if settings.comment_crawler_url and settings.comment_crawler_token
            else "douyin-builtin+api" if settings.media_crawler_api_url
            else "douyin-builtin+file" if settings.media_crawler_output_dir
            else "douyin-builtin"
        ),
    }


@app.post("/auth/session")
def create_auth_session(payload: AuthSessionRequest, response: Response) -> dict[str, object]:
    """用访问令牌换取 HttpOnly Cookie。

    浏览器的 `<video src>` / `<a href>` 没法带自定义请求头，媒体预览和下载必须
    靠 Cookie 才能通过鉴权。这个端点是公开的 —— 它本身就是校验令牌的地方。
    """
    expected = settings.auth_token
    if expected is None:
        if login_required():
            raise HTTPException(status_code=401, detail="请使用账号密码登录。")
        return {"authenticated": True, "auth_required": False}
    if not token_matches(payload.token, expected):
        raise HTTPException(status_code=401, detail="访问令牌不正确。")
    response.set_cookie(
        AUTH_COOKIE_NAME,
        payload.token,
        max_age=AUTH_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return {"authenticated": True, "auth_required": True}


@app.delete("/auth/session")
def delete_auth_session(response: Response) -> dict[str, object]:
    response.delete_cookie(AUTH_COOKIE_NAME)
    return {"authenticated": False}


@app.get("/config")
def public_model_config(request: Request, x_client_id: Annotated[str | None, Header()] = None) -> dict[str, object]:
    """Authenticated UI configuration; credentials never leave the server."""
    from app.asr_settings import public_settings
    from app.adapters.multi_asr import provider_catalog
    owner = _client_id_from_header(x_client_id)
    asr = public_settings(settings, owner) if owner or settings.auth_password_hash else {"default": settings.asr_provider, "providers": provider_catalog(settings)}
    return {
        "asr": asr,
        "llm": LlmSettingsStore(settings).public(owner),
        "platform_cookie_https_url": platform_cookies_api.https_entry_url(request, settings.local_https_origin),
    }


@app.get('/llm/settings')
def get_llm_settings(x_client_id: str | None = Header(default=None)):
    return LlmSettingsStore(settings).public(_client_id_from_header(x_client_id))


class LlmSourceRequest(BaseModel):
    source: Literal['server', 'account']


@app.put('/llm/source')
def set_llm_source(payload: LlmSourceRequest, request: Request, x_client_id: str | None = Header(default=None)):
    _check_origin(request)
    try:
        return LlmSettingsStore(settings).set_source(_client_id_from_header(x_client_id), payload.source)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@app.put('/llm/settings')
def save_llm_settings(payload: ModelProfile, request: Request, x_client_id: str | None = Header(default=None)):
    _check_origin(request)
    try:return LlmSettingsStore(settings).save(_client_id_from_header(x_client_id),payload)
    except ValueError as error:raise HTTPException(422,str(error)) from None
    except VideoInsightError as error:raise HTTPException(502,str(error)) from None


@app.delete('/llm/settings')
def delete_llm_settings(request: Request, x_client_id: str | None = Header(default=None)):
    _check_origin(request)
    try:return LlmSettingsStore(settings).clear(_client_id_from_header(x_client_id))
    except ValueError as error:raise HTTPException(422,str(error)) from None


@app.post('/llm/models')
def list_llm_models(payload: ModelProfile, request: Request, x_client_id: str | None = Header(default=None)):
    _check_origin(request)
    try:return model_catalog(settings,_client_id_from_header(x_client_id),payload)
    except ValueError as error:raise HTTPException(422,str(error)) from None
    except VideoInsightError as error:raise HTTPException(502,str(error)) from None


@app.get("/asr/settings")
def get_asr_settings(x_client_id: str | None = Header(default=None)) -> dict:
    from app.asr_settings import public_settings
    try: return public_settings(settings, _client_id_from_header(x_client_id))
    except ValueError as error: raise HTTPException(422, str(error)) from None


@app.put("/asr/settings/{provider}")
async def update_asr_settings(provider: Literal["siliconflow", "siliconflow_qwen", "cloudflare", "groq", "faster_whisper"], request: Request,
                              x_client_id: str | None = Header(default=None)) -> dict:
    from app.asr_settings import SettingsUpdate, save_settings
    from pydantic import ValidationError
    import json
    _check_origin(request)
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > 16384: raise HTTPException(413, "ASR 配置过大。")
    try: payload = SettingsUpdate.model_validate(json.loads(content))
    except (ValueError, ValidationError): raise HTTPException(422, "配置格式无效，请检查字段和超时范围（5–600 秒）。") from None
    try: return save_settings(settings, _client_id_from_header(x_client_id), provider, payload)
    except ValueError as error: raise HTTPException(422, str(error)) from None


@app.delete("/asr/settings/{provider}")
def delete_asr_settings(provider: Literal["siliconflow", "siliconflow_qwen", "cloudflare", "groq", "faster_whisper"], request: Request,
                        x_client_id: str | None = Header(default=None)) -> dict:
    from app.asr_settings import clear_settings
    _check_origin(request)
    try: return clear_settings(settings, _client_id_from_header(x_client_id), provider)
    except ValueError as error: raise HTTPException(422, str(error)) from None


@app.post("/asr/settings/{provider}/check")
def check_asr_settings(provider: Literal["siliconflow", "siliconflow_qwen", "cloudflare", "groq", "faster_whisper"], request: Request,
                       x_client_id: str | None = Header(default=None)) -> dict:
    from app.asr_settings import check_settings
    _check_origin(request)
    try: return check_settings(settings, _client_id_from_header(x_client_id), provider)
    except ValueError as error: raise HTTPException(422, str(error)) from None


@app.post("/parse-link")
def parse_link(request: ParseLinkRequest) -> dict[str, object]:
    """从分享文案/纯链接中解析出干净 URL、平台、作者、标题与标准化标签。

    前端在用户输入时实时调用，用于预览与编辑标签；后端 /analyze 也会自动归一化，
    因此即使直接提交原始文案也能正常工作。
    """
    return parse_share_text(request.text).to_dict()


class BilibiliBatchPreview(BaseModel):
    text: str = Field(min_length=1, max_length=8192)
    page: int = Field(default=1, ge=1)
    kind: Literal["parts", "collection"] = "parts"


@app.post("/bilibili/batch/preview")
def preview_bilibili_links(payload: BilibiliBatchPreview, request: Request, response: Response) -> dict:
    _check_origin(request)
    response.headers["Cache-Control"] = "private, no-store"
    url = parse_share_text(payload.text).url or payload.text.strip()
    try:
        with TemporaryDirectory(prefix="videoinsight-bili-preview-") as temp:
            # A space collection uses the same account's Bilibili platform grant.
            with _task_cookie_file("https://www.bilibili.com/", Path(temp)) as cookies:
                args = ["--cookies", str(cookies)] if cookies else []
                return preview_bilibili_batch(url, args, page=payload.page, kind=payload.kind)
    except (VideoInsightError, UnsafeURL) as exc:
        raise HTTPException(400, str(exc)) from exc
    except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(502, "暂时无法读取 B 站列表，请检查平台授权和网络后重试。") from exc


@app.post("/analyze", response_model=AnalyzeResponse, status_code=202)
def submit_analysis(
    request: AnalyzeRequest,
    http_request: Request,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
    idempotency_key: Annotated[UUID4 | None, Header()] = None,
) -> AnalyzeResponse:
    _check_origin(http_request)
    local_interactive = comments_api.can_auto_interactive_douyin(http_request, settings)
    if current_api_key() is not None:
        # Never trust request-body client_id when authenticated by a personal API Key.
        request.client_id = _client_id_from_header(x_client_id)
    else:
        if request.client_id and request.client_id.startswith(ACCOUNT_OWNER_PREFIX) and not account_owner():
            raise HTTPException(403, "任务账号身份不能通过客户端指定。")
        if account_owner() or not request.client_id:
            # 允许请求体显式携带，也允许通过 header 传递；取其一
            request.client_id = _client_id_from_header(x_client_id)

    # 分享文案归一化：从“复制打开抖音，看看【...】《...》... https://... lcN:/”中
    # 自动裁剪出干净链接；并自动填充从文案提取的标题/作者作为标签。
    parsed = parse_share_text(request.url)
    if parsed.url:
        request.url = parsed.url
        if not request.label and parsed.label:
            request.label = parsed.label
    if account_owner() or (current_api_key() is not None and not current_api_key().is_admin):
        try:
            request.url = canonical_media_url(request.url)
        except UnsafeURL as exc:
            raise HTTPException(400, str(exc)) from exc
    from app.adapters.multi_asr import pin_provider
    request = pin_provider(request, settings)
    admin_owner = admin_task_owner()
    owner_id = _task_owner_from_header(x_client_id) if current_api_key() is not None else (admin_owner or request.client_id)
    if request.project_id:
        if ProjectStore(task_store.db_path).get(request.project_id, owner_id) is None:
            raise HTTPException(404, "所选项目不存在。")
    task_id = None
    lock = nullcontext()
    if idempotency_key is not None:
        # Namespace retries by owner without exposing the raw submission key.
        digest = sha256(f"{idempotency_key.hex}:{owner_id or ''}".encode()).hexdigest()
        task_id = digest[:32]
        lock = LINK_SUBMISSION_LOCKS[int(digest[-2:], 16) % len(LINK_SUBMISSION_LOCKS)]
    with lock:
        task = _owned_task(task_id, owner_id) if task_id else None
        if task is None and idempotency_key is not None and admin_owner and request.client_id:
            # An in-flight retry already knows the original browser and submission IDs.
            legacy_id = sha256(f"{idempotency_key.hex}:{request.client_id}".encode()).hexdigest()[:32]
            legacy = task_store.get(legacy_id)
            if legacy is not None and legacy.owner_id in {admin_owner, request.client_id}:
                task = legacy
        if task:
            if task.request.url != request.url or task.request.mode != request.mode:
                raise HTTPException(409, "这次提交已用于另一项任务，请重新选择视频。")
            if admin_owner and request.client_id and task.owner_id == request.client_id:
                task_store.adopt_browser_tasks(request.client_id, admin_owner, task_id=task.task_id)
        else:
            task = task_store.create(request, task_id=task_id, owner_id=owner_id)
            try:
                task_queue.submit(task.task_id, task_store, run_analysis_task, task.task_id, request, task_store,
                                  local_interactive)
            except TaskQueueFull as exc:
                task_store.delete(task.task_id)
                raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "3"}) from exc
    return AnalyzeResponse(
        task_id=task.task_id,
        status=task.status,
        status_url=f"/tasks/{task.task_id}",
    )


@app.post("/analyze-file", response_model=AnalyzeResponse, status_code=202)
def submit_file_analysis(
    file: UploadFile = File(...),
    mode: AnalysisMode = Form(AnalysisMode.summary),
    use_mock: bool | None = Form(None),
    asr_provider: str | None = Form(None),
    asr_require_timestamps: bool | None = Form(None),
    asr_paid_authorized: bool | None = Form(None),
    asr_fallback_authorized: bool | None = Form(None),
    llm_provider: str | None = Form(None),
    llm_base_url: str | None = Form(None),
    llm_model: str | None = Form(None),
    llm_api_key: str | None = Form(None),
    llm_protocol: str | None = Form(None),
    project_id: str | None = Form(None),
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
) -> AnalyzeResponse:
    owner_id = _task_owner_from_header(x_client_id)
    if project_id:
        if ProjectStore(task_store.db_path).get(project_id, owner_id) is None:
            raise HTTPException(404, "所选项目不存在。")
    request = AnalyzeRequest(
        asr_provider=asr_provider,
        asr_paid_authorized=asr_paid_authorized, asr_fallback_authorized=asr_fallback_authorized,
        url=f"upload://{file.filename or 'uploaded-media'}",
        label=file.filename,
        mode=mode,
        use_mock=use_mock,
        client_id=_client_id_from_header(x_client_id),
        project_id=project_id,
        llm_provider=llm_provider,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        llm_protocol=llm_protocol,
        **({"asr_require_timestamps": asr_require_timestamps} if asr_require_timestamps is not None else {}),
    )
    from app.adapters.multi_asr import pin_provider
    request = pin_provider(request, settings)
    task = task_store.create(request, owner_id=admin_task_owner())
    try:
        media_path = _save_upload(file, task.task_id)
    except BaseException:
        # 上传失败不能留下一条永远停在 queued 的僵尸记录（此前会留）。
        task_store.delete(task.task_id)
        remove_task_artifacts(settings, task.task_id)
        raise
    try:
        task_queue.submit(
            task.task_id, task_store, run_file_analysis_task, task.task_id, request, media_path, task_store
        )
    except TaskQueueFull as exc:
        task_store.delete(task.task_id)
        remove_task_artifacts(settings, task.task_id)
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "3"}) from exc
    return AnalyzeResponse(
        task_id=task.task_id,
        status=task.status,
        status_url=f"/tasks/{task.task_id}",
    )


@app.get("/uploads/config")
def upload_configuration() -> dict[str, int]:
    uploads = UploadStore(settings)
    return {
        "max_file_size": settings.max_upload_mb * 1024 * 1024,
        "chunk_size": uploads.chunk_size,
        "retention_hours": max(1, settings.upload_retention_hours),
    }


@app.post("/uploads", status_code=201)
def initialize_upload(metadata: UploadInit, x_client_id: str | None = Header(default=None)) -> dict[str, object]:
    return UploadStore(settings).create(metadata, _client_id_from_header(x_client_id))


@app.get("/uploads/{upload_id}")
def upload_status(upload_id: str, x_client_id: str | None = Header(default=None)) -> dict[str, object]:
    return UploadStore(settings).status(upload_id, _client_id_from_header(x_client_id))


@app.put("/uploads/{upload_id}/chunks/{index}")
async def receive_upload_chunk(
    upload_id: str, index: int, request: Request,
    x_chunk_sha256: str = Header(pattern=r"^[0-9a-f]{64}$"),
    x_client_id: str | None = Header(default=None),
) -> dict[str, object]:
    owner = _client_id_from_header(x_client_id)
    uploads = UploadStore(settings)
    session = await asyncio.to_thread(uploads.status, upload_id, owner)
    if not 0 <= index < session["total_chunks"]:
        raise HTTPException(422, "分片序号无效。")
    expected = min(session["chunk_size"], session["size"] - index * session["chunk_size"])
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > expected:
            raise HTTPException(413, "分片超过规定长度。")
        data.extend(block)
    return await asyncio.to_thread(uploads.write_chunk, upload_id, owner, index, bytes(data), x_chunk_sha256)


@app.post("/uploads/{upload_id}/complete", response_model=AnalyzeResponse, status_code=202)
def complete_upload(
    upload_id: str, options: UploadOptions, x_client_id: str | None = Header(default=None),
) -> AnalyzeResponse:
    def enqueue(task: TaskRecord, media_path: Path) -> None:
        task_queue.submit(task.task_id, task_store, run_file_analysis_task, task.task_id, task.request, media_path, task_store)

    try:
        task = UploadStore(settings).complete(
            upload_id, _client_id_from_header(x_client_id), options, task_store, enqueue,
            task_owner_id=admin_task_owner(),
        )
    except TaskQueueFull as exc:
        raise HTTPException(429, detail=str(exc), headers={"Retry-After": "3"}) from exc
    return AnalyzeResponse(task_id=task.task_id, status=task.status, status_url=f"/tasks/{task.task_id}")


@app.delete("/uploads/{upload_id}", status_code=204)
def cancel_upload(upload_id: str, x_client_id: str | None = Header(default=None)) -> Response:
    UploadStore(settings).cancel(upload_id, _client_id_from_header(x_client_id))
    return Response(status_code=204)


@app.post("/cookies")
def upload_cookies(file: UploadFile = File(...)) -> dict[str, object]:
    target = _cookie_storage_path()
    raw = file.file.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise HTTPException(status_code=413, detail="Cookies 文件不能超过 256 KB。")
    try:
        write_normalized_cookie_file(target, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Cookies 格式无法解析：{exc}") from exc
    return {
        "saved": True,
        "path": str(target),
        "size": target.stat().st_size,
        **summarize_cookie_file(target),
    }


@app.get("/cookies/status")
def get_cookies_status(request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "private, no-store"
    shared_mode = comment_login_api.shared_platform_login_mode(request)
    authorization = (
        {"mode": shared_mode, "desktop_available": shared_mode == "desktop", "qr_available": shared_mode == "remote",
         "reason": None, "shared_douyin_login": True}
        if shared_mode else cookie_browser_capabilities(settings)
    )
    shared = shared_douyin_cookie_text(settings)
    summary = ({"exists": True, **summarize_cookie_text(shared)} if shared is not None
               else summarize_cookie_file(_cookie_storage_path()))
    login_session = comment_login_api.active_remote_session(request) if shared_mode == "remote" else None
    return {
        **summary,
        "authorization": authorization,
        "login_session": login_session,
        "scope": "account" if account_owner() else "administrator",
        "local_helper": helper_capabilities(request, settings),
    }


@app.delete("/cookies")
def clear_cookies(request: Request, response: Response) -> dict[str, object]:
    _check_origin(request)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        with cancel_for_account(request, settings, clear_comment_credentials=True):
            removed = remote_qr_manager.clear_cookies(settings, account_owner())
    except (OSError, ValueError):
        raise HTTPException(500, "登录态清除失败，请稍后重试；原有任务未受影响。") from None
    comments_cleared = True
    if settings.comment_crawler_url and settings.comment_crawler_token:
        try:
            service_request("DELETE", "/platforms/dy/cookies", config=settings,
                            **private_service_params(settings))
        except HTTPException:
            comments_cleared = False
    return {
        "cleared": True, "removed": removed, "comments_cleared": comments_cleared,
        "scope": "account" if account_owner() else "administrator",
        "message": "已清除本账号保存的抖音登录态。",
    }


@app.post("/cookies/qr/start")
def start_qr_cookie_login(
    request: Request, response: Response, x_client_id: str | None = Header(default=None),
    comment_job_id: str | None = None,
) -> dict[str, object]:
    if comment_login_api.shared_platform_login_mode(request):
        return comment_login_api.start_douyin_login(request, response, for_video=True, comment_job_id=comment_job_id)
    response.headers["Cache-Control"] = "no-store"
    try:
        return start_qr_login(settings, _client_id_from_header(x_client_id))
    except RemoteQRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except QRLoginError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/cookies/qr/{session_id}/status")
def get_qr_cookie_login_status(
    session_id: str, request: Request, response: Response, x_client_id: str | None = Header(default=None),
) -> dict[str, object]:
    if comment_login_api.shared_platform_login_mode(request):
        return comment_login_api.status(session_id, request, response)
    response.headers["Cache-Control"] = "no-store"
    try:
        return check_qr_login(session_id, settings, _client_id_from_header(x_client_id))
    except RemoteQRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except QRLoginError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/cookies/qr/{session_id}")
def cancel_qr_cookie_login(
    session_id: str, request: Request, response: Response, x_client_id: str | None = Header(default=None),
) -> dict[str, object]:
    if comment_login_api.shared_platform_login_mode(request):
        return comment_login_api.cancel(session_id, request, response)
    response.headers["Cache-Control"] = "no-store"
    try:
        return remote_qr_manager.cancel(session_id, _client_id_from_header(x_client_id))
    except RemoteQRLoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/cookies/browser/start")
def start_browser_cookie_capture() -> dict[str, object]:
    try:
        return start_cookie_browser(settings)
    except BrowserCookieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/cookies/browser/status")
def get_browser_cookie_capture_status() -> dict[str, object]:
    try:
        return cookie_browser_status(settings)
    except BrowserCookieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/cookies/browser/capture")
def capture_browser_cookies() -> dict[str, object]:
    try:
        return capture_douyin_cookies(settings)
    except BrowserCookieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/tasks", response_model=list[TaskRecord] | list[TaskSummary])
def list_tasks(
    status: TaskStatus | None = None,
    project_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
    view: Literal["full", "summary"] = "full",
) -> list[TaskRecord] | list[TaskSummary]:
    listing = task_store.list_summaries if view == "summary" else task_store.list_tasks
    tasks = listing(
        limit=limit,
        status=status,
        client_id=_task_owner_from_header(x_client_id),
        project_id=project_id,
    )
    _redact_admin_browser_ids(tasks)
    return tasks


@app.get("/queue")
def queue_overview(
    x_client_id: str | None = Header(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, object]:
    client_id = _task_owner_from_header(x_client_id)
    pool = task_queue.snapshot()
    positions = {task_id: index + 1 for index, task_id in enumerate(pool.pop("queued_task_ids"))}
    pool.pop("active_task_ids")
    tasks = task_store.list_summaries(limit=limit, client_id=client_id)
    seen = {task.task_id for task in tasks}
    for status in (TaskStatus.running, TaskStatus.queued, TaskStatus.paused):
        for task in task_store.list_summaries(limit=200, status=status, client_id=client_id):
            if task.task_id not in seen:
                tasks.append(task)
                seen.add(task.task_id)
    for task in tasks:
        if task.status == TaskStatus.running:
            snap = get_snapshot(task.task_id, settings.results_dir)
            if snap:
                task.progress = snap["progress"]
                task.stage = snap["stage"]
        elif task.status == TaskStatus.succeeded:
            task.progress = 100
            task.stage = "done"
        elif task.status == TaskStatus.queued:
            task.queue_position = positions.get(task.task_id)
    _redact_admin_browser_ids(tasks)
    return {
        "pool": pool,
        "counts": task_store.status_counts(client_id),
        "tasks": [task.model_dump(mode="json") for task in tasks],
        "engine": {
            "asr": "local" if settings.asr_provider == "faster_whisper" else "cloud",
            "asr_provider": settings.asr_provider,
            "asr_model": settings.asr_model,
            "asr_global_workers": settings.asr_global_workers,
            "local_gpu_inference": False,
        },
    }


@app.get("/tasks/{task_id}", response_model=TaskRecord)
def get_task(
    task_id: str,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
) -> TaskRecord:
    task = _owned_task(task_id, _task_owner_from_header(x_client_id))
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    # 运行中且存在实时追踪时，把真实进度/阶段/ETA 填入响应（Mock 或追踪缺失则留空）。
    if task.status == TaskStatus.running:
        snap = get_snapshot(task_id, settings.results_dir)
        if snap is not None:
            task.progress = snap["progress"]
            task.stage = snap["stage"]
            task.eta_seconds = snap["eta_seconds"]
            task.media_duration_seconds = snap["media_duration"]
            task.transcribe_done = snap["transcribe_done"]
            task.transcribe_total = snap["transcribe_total"]
            task.transcribe_seconds = snap["transcribe_seconds"]
            task.elapsed_seconds = snap["elapsed_seconds"]
            task.estimated_total_seconds = snap["estimated_total_seconds"]
    _redact_admin_browser_ids((task,))
    return task


@app.post("/tasks/{task_id}/used")
def mark_task_used(
    task_id: str,
    x_client_id: str | None = Header(default=None),
) -> dict[str, str]:
    used_at = task_store.mark_used(task_id, _task_owner_from_header(x_client_id))
    if used_at is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task_id": task_id, "used_at": used_at.isoformat()}


@app.get("/tasks/{task_id}/events")
def task_events(
    task_id: str,
    x_client_id: str | None = Header(default=None),
) -> StreamingResponse:
    initial = get_task(task_id, x_client_id)

    async def events():
        task = initial
        transcript: str | None = None
        output = ""
        first = True
        while True:
            if task.status in (TaskStatus.succeeded, TaskStatus.failed, TaskStatus.paused):
                yield encode_event("complete", task.model_dump(mode="json"))
                return
            current_transcript = task.result.transcript if task.result else None
            current_output = task.result.output if task.result else ""
            if first or current_transcript != transcript or not current_output.startswith(output):
                yield encode_event("snapshot", task.model_dump(mode="json"))
                transcript, output, first = current_transcript, current_output, False
            else:
                if current_output != output:
                    yield encode_event("delta", {"text": current_output[len(output):]})
                    output = current_output
                progress = task.model_dump(mode="json", exclude={"result", "request", "error"})
                yield encode_event("progress", progress)
            await asyncio.sleep(0.5)
            try:
                task = await asyncio.to_thread(get_task, task_id, x_client_id)
            except HTTPException as exc:
                yield encode_event("error", {"detail": exc.detail, "status": exc.status_code})
                return

    return StreamingResponse(events(), media_type="text/event-stream", headers=STREAM_HEADERS)


@app.post("/tasks/{task_id}/pause", response_model=TaskRecord)
def pause_task(
    task_id: str,
    x_client_id: str | None = Header(default=None),
) -> TaskRecord:
    owner = _task_owner_from_header(x_client_id)
    task = _owned_task(task_id, owner)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status in (TaskStatus.succeeded, TaskStatus.failed):
        raise HTTPException(status_code=409, detail="任务已结束，无需暂停。")
    if task.status != TaskStatus.paused:
        task_queue.pause_task(task_id, task_store, generation=task.run_generation)
    updated = _owned_task(task_id, owner)
    if updated is None:
        raise HTTPException(status_code=404, detail="Task not found")
    _redact_admin_browser_ids((updated,))
    return updated


@app.post("/tasks/{task_id}/resume", response_model=AnalyzeResponse, status_code=202)
def resume_task(
    task_id: str,
    x_client_id: str | None = Header(default=None),
) -> AnalyzeResponse:
    owner = _task_owner_from_header(x_client_id)
    existing = _owned_task(task_id, owner)
    if existing is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if existing.status != TaskStatus.paused:
        raise HTTPException(status_code=409, detail="只有已暂停的任务可以继续执行。")
    resumed = task_store.resume_paused(task_id, existing.owner_id)
    if resumed is None:
        raise HTTPException(status_code=409, detail="任务状态已变更，请刷新后重试。")
    task_queue.clear_stop(task_id)
    try:
        if resumed.request.url.startswith("upload://"):
            from app.task_queue import _recover_uploaded_file
            media_path = _recover_uploaded_file(settings, task_id)
            if media_path is None:
                task_store.revert_resume_to_paused(task_id, resumed.run_generation, "未找到已上传的原文件，请重新上传。")
                raise HTTPException(status_code=409, detail="未找到已上传的原文件，请重新上传。")
            task_queue.submit(
                task_id, task_store, run_file_analysis_task, task_id, resumed.request, media_path, task_store,
                generation=resumed.run_generation,
            )
        elif resumed.request.url.startswith(REGENERATION_PREFIX):
            task_queue.submit(
                task_id, task_store, run_regeneration_task, task_id, resumed.request, task_store, settings,
                generation=resumed.run_generation,
            )
        else:
            task_queue.submit(
                task_id, task_store, run_analysis_task, task_id, resumed.request, task_store,
                generation=resumed.run_generation,
            )
    except TaskQueueFull as exc:
        task_store.revert_resume_to_paused(task_id, resumed.run_generation, str(exc))
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "3"}) from exc
    except ValueError as exc:
        task_store.revert_resume_to_paused(task_id, resumed.run_generation, str(exc))
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        task_store.revert_resume_to_paused(task_id, resumed.run_generation, f"任务恢复入队失败：{exc}")
        raise
    return AnalyzeResponse(task_id=task_id, status=TaskStatus.queued, status_url=f"/tasks/{task_id}")


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(
    task_id: str,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
) -> None:
    task = _owned_task(task_id, _task_owner_from_header(x_client_id))
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    from app.task_control import task_io_lock
    with task_io_lock(task_id):
        task_queue.delete_task(task_id, task_store)
        _remove_task_files(task_id)
    if task.request.url.startswith(REGENERATION_PREFIX):
        RegenerationStore(settings).discard(task_id)


@app.post("/tasks/{task_id}/regenerate", response_model=AnalyzeResponse, status_code=202)
def regenerate_analysis(task_id: str, request: RegenerateRequest, x_client_id: str | None = Header(default=None)):
    owner = _task_owner_from_header(x_client_id)
    if _owned_task(task_id, owner) is None:
        raise HTTPException(404, "Task not found")
    snapshots = RegenerationStore(settings)
    with snapshots.lock:
        new_id, analysis_request = snapshots.create(task_id, owner, request)
        if analysis_request is not None:
            try:
                task_queue.submit(new_id, task_store, run_regeneration_task,
                                  new_id, analysis_request, task_store, settings)
            except TaskQueueFull as exc:
                snapshots.discard(new_id, task=True)
                raise HTTPException(429, str(exc), headers={"Retry-After": "3"}) from exc
        task = task_store.get(new_id)
    return AnalyzeResponse(task_id=new_id, status=task.status, status_url=f"/tasks/{new_id}")


@app.post("/tasks/{task_id}/chat", response_model=ChatResponse)
def chat_with_task(
    task_id: str,
    request: ChatRequest,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
) -> ChatResponse:
    """基于某个已完成任务的转写稿回答用户提问（真实调用 LLM / Mock 分析器）。

    优先使用请求中携带的用户自备模型配置（llm_api_key 等）；
    未提供时回退到服务器 Settings 配置（真实或 Mock）。
    """
    from app.chat_memory import SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS, build_memory_messages
    from app.prompts import SINGLE_VIDEO_CHAT_SYSTEM_PROMPT, build_static_source_block

    llm, question, transcript, metadata, evidence = _prepare_task_chat(task_id, request, x_client_id)
    started = perf_counter()
    memory_diag = None
    transcript_diag: dict[str, object] = {}
    try:
        if evidence:
            answer = (
                evidence["direct_answer"]
                if evidence["direct_answer"] is not None
                else llm.chat(question, transcript, metadata=metadata, history=evidence["history"])
            )
        else:
            total_chars = len(transcript)
            truncated_transcript = total_chars > SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS
            if truncated_transcript:
                bounded_transcript = (
                    transcript[:SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS]
                    + f"\n\n[...该视频后续转写稿因上下文预算已截断，当前仅包含前 {SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS} / {total_chars} 字...]"
                )
            else:
                bounded_transcript = transcript
            transcript_diag = {
                "transcript_truncated": truncated_transcript,
                "transcript_included_chars": min(total_chars, SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS),
                "transcript_total_chars": total_chars,
            }
            static_block = build_static_source_block(bounded_transcript, metadata, is_project=False)
            model_messages, memory_diag = build_memory_messages(
                system_prompt=SINGLE_VIDEO_CHAT_SYSTEM_PROMPT,
                static_source_block=static_block,
                question=question,
                history=[m.model_dump() for m in request.history],
            )
            answer = llm.chat_with_messages(
                model_messages,
                system_prompt=SINGLE_VIDEO_CHAT_SYSTEM_PROMPT,
                metadata=metadata,
                cache_prefix_index=0,
            )
    except VideoInsightError as exc:
        raise HTTPException(status_code=502, detail=f"AI 对话失败：{exc}") from exc
    if evidence:
        diagnostics = {**evidence['diagnostics'], **citation_diagnostics(answer,evidence['sources']),
                       'answer_seconds':round(perf_counter()-started,6), 'usage':getattr(llm,'last_usage',None)}
        return ChatResponse(answer=answer,sources=evidence['sources'],diagnostics=diagnostics)
    return ChatResponse(
        answer=answer,
        diagnostics={
            **transcript_diag,
            "memory": memory_diag,
            "answer_seconds": round(perf_counter() - started, 6),
            "usage": getattr(llm, "last_usage", None),
        },
    )


def _prepare_task_chat(task_id: str, request: ChatRequest, x_client_id: str | None):
    question = request.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="请输入要提问的内容。")

    task = _owned_task(task_id, _task_owner_from_header(x_client_id))
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status is not TaskStatus.succeeded or task.result is None:
        raise HTTPException(status_code=422, detail="任务尚未完成，请等待分析完成后再提问")

    transcript = _task_transcript(task.result)
    if not transcript.strip():
        raise HTTPException(status_code=422, detail="该任务没有可用的转写稿，无法进行对话。")

    use_mock = settings.mock_mode if task.request.use_mock is None else task.request.use_mock
    if request.llm_api_key:
        # 用户自备模型：使用用户提供的 provider / base_url / model / api_key
        llm = OpenAICompatibleAnalyzer(
            settings,
            provider=request.llm_provider,
            base_url=request.llm_base_url,
            model=request.llm_model,
            api_key=request.llm_api_key,
            protocol=request.llm_protocol,
        )
    else:
        saved=LlmSettingsStore(settings).load(_client_id_from_header(x_client_id))
        llm = analyzer_for(settings,_client_id_from_header(x_client_id)) if saved or not use_mock else MockLlmAnalyzer()
    metadata = _chat_metadata(task.result)
    evidence = None
    if request.retrieval:
        index_dir = task_store.db_path.parent / 'retrieval-index'
        try:
            evidence = prepare_evidence(task_id, task.result, question,
                [m.model_dump() for m in request.history], index_dir, metadata=metadata)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        if _owned_task(task_id, _task_owner_from_header(x_client_id)) is None:
            delete_index(index_dir,task_id)
            raise HTTPException(404,'Task not found')
        transcript = evidence['transcript']
    return llm, question, transcript, metadata, evidence


@app.post("/tasks/{task_id}/chat/stream")
def stream_task_chat(
    task_id: str,
    request: ChatRequest,
    x_client_id: str | None = Header(default=None),
) -> StreamingResponse:
    from app.chat_memory import SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS, build_memory_messages
    from app.prompts import SINGLE_VIDEO_CHAT_SYSTEM_PROMPT, build_static_source_block

    llm, question, transcript, metadata, evidence = _prepare_task_chat(task_id, request, x_client_id)
    model_messages = None
    memory_diag = None
    transcript_diag: dict[str, object] = {}
    if not evidence:
        total_chars = len(transcript)
        truncated_transcript = total_chars > SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS
        if truncated_transcript:
            bounded_transcript = (
                transcript[:SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS]
                + f"\n\n[...该视频后续转写稿因上下文预算已截断，当前仅包含前 {SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS} / {total_chars} 字...]"
            )
        else:
            bounded_transcript = transcript
        transcript_diag = {
            "transcript_truncated": truncated_transcript,
            "transcript_included_chars": min(total_chars, SINGLE_VIDEO_FULL_TRANSCRIPT_BUDGET_CHARS),
            "transcript_total_chars": total_chars,
        }
        static_block = build_static_source_block(bounded_transcript, metadata, is_project=False)
        model_messages, memory_diag = build_memory_messages(
            system_prompt=SINGLE_VIDEO_CHAT_SYSTEM_PROMPT,
            static_source_block=static_block,
            question=question,
            history=[m.model_dump() for m in request.history],
        )

    def events():
        started = perf_counter()
        first_content = None
        pieces = []
        try:
            if evidence:
                yield encode_event('sources',{'sources':evidence['sources'],'diagnostics':evidence['diagnostics']})
            if evidence:
                output = (
                    [evidence['direct_answer']]
                    if evidence['direct_answer'] is not None
                    else llm.chat_stream(question, transcript, metadata=metadata, history=evidence['history'])
                )
            else:
                output = llm.chat_with_messages_stream(
                    model_messages,
                    system_prompt=SINGLE_VIDEO_CHAT_SYSTEM_PROMPT,
                    metadata=metadata,
                    cache_prefix_index=0,
                )
            for text in output:
                if first_content is None and text:
                    first_content = round(perf_counter()-started,6)
                if evidence: pieces.append(text)
                yield encode_event("delta", {"text": text})
            if evidence:
                diagnostics={**evidence['diagnostics'],**citation_diagnostics(''.join(pieces),evidence['sources']),
                    'first_content_seconds':first_content,'answer_seconds':round(perf_counter()-started,6),
                    'usage':getattr(llm,'last_usage',None)}
                yield encode_event('done',{'diagnostics':diagnostics})
            else:
                yield encode_event("done", {
                    "diagnostics": {
                        **transcript_diag,
                        "memory": memory_diag,
                        "first_content_seconds": first_content,
                        "answer_seconds": round(perf_counter() - started, 6),
                        "usage": getattr(llm, "last_usage", None),
                    },
                })
        except VideoInsightError as exc:
            yield encode_event("error", {"detail": f"AI 对话失败：{exc}"})
        except Exception:
            LOGGER.exception("AI chat stream failed for task %s", task_id)
            yield encode_event("error", {"detail": "AI 对话暂时中断，请稍后重试。"})

    return StreamingResponse(events(), media_type="text/event-stream", headers=STREAM_HEADERS)


@app.post("/llm/test")
def test_llm_config(request: LlmTestRequest, x_client_id: str | None = Header(default=None)) -> dict[str, object]:
    """模型配置连通性自检：用一条极短请求验证 Base URL / 模型 / Key / 协议是否可用。

    不写入任务记录，可使用当前账号已保存的配置。
    """
    owner=_client_id_from_header(x_client_id)
    saved=LlmSettingsStore(settings).load(owner)
    if not request.llm_api_key.strip() and not LlmSettingsStore(settings).public(owner)['configured']:
        raise HTTPException(status_code=422, detail="请先填写 API Key。")
    llm = OpenAICompatibleAnalyzer(
        settings,
        provider=request.llm_provider,
        base_url=request.llm_base_url,
        model=request.llm_model,
        api_key=request.llm_api_key,
        protocol=request.llm_protocol,
    ) if request.llm_api_key.strip() else OpenAICompatibleAnalyzer(settings)
    if not request.llm_api_key.strip() and saved:
        try:
            config=credentials_for(settings,owner,ModelProfile(provider=request.llm_provider or saved['provider'],
                base_url=request.llm_base_url or saved['base_url'],model=request.llm_model or saved['model'],
                protocol=request.llm_protocol or saved['protocol']))
        except ValueError as error:raise HTTPException(422,str(error)) from None
        llm=OpenAICompatibleAnalyzer(settings,provider=config['provider'],base_url=config['base_url'],
            model=config['model'],api_key=config['api_key'],protocol=config['protocol'])
    try:
        result = llm.probe()
    except VideoInsightError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "连接测试失败，请检查模型配置或稍后重试。"}
    return result


def _task_transcript(result: AnalysisResult) -> str:
    """取任务转写稿；transcript 为空时回退用 segments 拼接（保留时间戳）。"""
    if result.transcript.strip():
        return result.transcript
    return format_transcript(result.segments, include_timestamps=True)


def _chat_metadata(result: AnalysisResult) -> dict[str, str]:
    media = result.media
    return _build_metadata(title=media.title, author=media.author, duration=media.duration,
                           url=media.source_url, source_kind=media.source_kind, image_count=media.image_count,
                           audio_used_for_transcript=bool((result.diagnostics or {}).get("audio_used_for_transcript")))


def _remove_task_files(task_id: str) -> None:
    """删除任务的全部磁盘产物（结果 JSON、临时目录、媒体目录）。

    真正的清理逻辑在 cleanup.remove_task_artifacts —— 让删除接口和保留期回收
    共用同一份"什么算产物"的定义，避免两处规则漂移。
    """
    remove_task_artifacts(settings, task_id)


@app.get("/tasks/{task_id}/subtitles")
def export_subtitles(task_id: str, format: Literal["srt", "vtt"] = "srt",
                     x_client_id: str | None = Header(default=None),
                     client_cookie: str | None = Cookie(default=None, alias=CLIENT_COOKIE_NAME)) -> Response:
    from app.subtitles import render_subtitles
    task = _owned_task(task_id, _task_owner_from_media_request(x_client_id, client_cookie))
    if task is None:
        raise HTTPException(404, "Task not found")
    if task.result is None or not task.result.diagnostics.get("asr_timestamps", True):
        raise HTTPException(409, "此任务没有真实时间戳，无法导出字幕。")
    segments = task.result.segments
    if task.result.diagnostics.get("legacy_study_transcript") is True:
        segments = [segment for segment in segments if segment.start < segment.end]
    try: content = render_subtitles(segments, format)
    except ValueError: raise HTTPException(409, "此任务没有有效字幕时间轴。") from None
    return Response(content, media_type="text/vtt" if format == "vtt" else "application/x-subrip",
                    headers={"Content-Disposition": f'attachment; filename="{task_id}.{format}"'})


@app.get('/tasks/{task_id}/images/{number}')
def get_task_image(task_id: str, number: int,
                   x_client_id: str | None = Header(default=None),
                   client_cookie: str | None = Cookie(default=None, alias=CLIENT_COOKIE_NAME)) -> FileResponse:
    task = _owned_task(task_id, _task_owner_from_media_request(x_client_id, client_cookie))
    if task is None or task.result is None:
        raise HTTPException(404, 'Image not found')
    paths = task.result.media.image_paths
    if not 1 <= number <= len(paths):
        raise HTTPException(404, 'Image not found')
    path = Path(paths[number - 1])
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    root = settings.tmp_dir
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    expected = root.resolve() / task_id / 'images' / f'{number:04d}.png'
    if path.resolve() != expected or not path.is_file():
        raise HTTPException(404, 'Image not found')
    return FileResponse(path, media_type='image/png')


@app.get("/tasks/{task_id}/media")
def get_task_media(
    task_id: str,
    download: bool = False,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
    client_cookie: str | None = Cookie(default=None, alias=CLIENT_COOKIE_NAME),
) -> FileResponse:
    """返回任务关联的媒体文件（默认是转写用的音频/原始文件）：内联预览，?download=1 触发下载。"""
    client_id = _task_owner_from_media_request(x_client_id, client_cookie)
    media_path = _resolve_media_path(_owned_task(task_id, client_id))
    if media_path is None:
        raise HTTPException(status_code=404, detail="Media not found")
    return _media_response(media_path, download)


@app.get("/tasks/{task_id}/video")
def get_task_video(
    task_id: str,
    download: bool = False,
    x_client_id: str | None = Header(default=None, description="客户端身份标识（浏览器持久化 UUID）"),
    client_cookie: str | None = Cookie(default=None, alias=CLIENT_COOKIE_NAME),
) -> FileResponse:
    """返回完整视频；抖音转写缓存按需另取源视频，上传及其他已存视频直接返回。"""
    client_id = _task_owner_from_media_request(x_client_id, client_cookie)
    task = _owned_task(task_id, client_id)
    if task and task.result and task.result.media.source_kind == 'image_post':
        raise HTTPException(status_code=422, detail='这是图文作品，请在结果页查看原图或下载配乐。')
    if task is None or task.result is None:
        raise HTTPException(status_code=404, detail="Media not found")
    stored = _resolve_media_path(task)
    url = str(task.request.url)
    # Douyin transcription files are MP4 containers at reduced quality. Route
    # source requests through download_video, which handles full-quality reuse.
    if stored and (url.startswith("upload://") or (_is_video_extension(stored) and not is_douyin_url(url))):
        return _media_response(stored, download)
    if stored is None and (task.status is not TaskStatus.succeeded or not media_platform(url)):
        raise HTTPException(status_code=404, detail="Media not found")

    try:
        video_path = _ensure_source_video(task, stored)
    except VideoInsightError as exc:
        raise HTTPException(status_code=422, detail=f"源视频下载失败：{exc}") from exc
    return _media_response(video_path, download)


def _resolve_media_path(task: TaskRecord | None) -> Path | None:
    if task is None or task.result is None or not task.result.media.audio_path:
        return None
    media_path = Path(task.result.media.audio_path)
    if not media_path.is_absolute():
        media_path = PROJECT_ROOT / media_path
    return media_path if media_path.is_file() else None


def _is_video_extension(path: Path) -> bool:
    return path.suffix.lower() in {".mp4", ".webm", ".m4v", ".mov", ".ogv", ".mkv", ".avi", ".flv", ".ts"}


def _media_response(path: Path, download: bool) -> FileResponse:
    return FileResponse(
        path,
        filename=path.name,
        content_disposition_type="attachment" if download else "inline",
    )


def _ensure_source_video(task: TaskRecord, stored: Path | None) -> Path:
    task_dir = stored.parent if stored else settings.tmp_dir / task.task_id
    cached = sorted(task_dir.glob("*.video.mp4"))
    url = str(task.request.url)
    if cached and not is_douyin_url(url):
        return cached[0]
    if stored and media_hostname(url) == "v.douyin.com" and task_dir.name == task.task_id:
        # 抖音转写缓存的文件名含已验证的作品 ID，可供旧任务直接复用。
        match = re.fullmatch(r"douyin-([0-9]{1,30})\.(?:mp4|mp3)", stored.name)
        if match:
            url = f"https://www.douyin.com/video/{match[1]}"
    # 抖音链接走分享页下载器（yt-dlp 被 a_bogus 签名墙拦截）；其余平台维持 yt-dlp。
    downloader = select_downloader(url, settings.tmp_dir, use_mock=False)
    if not hasattr(downloader, "download_video"):
        downloader = YtDlpDownloader(settings.tmp_dir)
    return downloader.download_video(url, task.task_id)


def _save_upload(file: UploadFile, task_id: str) -> Path:
    """把上传文件落到 media/<task_id>/，超过上限立即中止并删掉半成品。

    必须边写边计数：Content-Length 由客户端提供、不可信，而"先整份落盘再判断
    大小"等于让一个请求写满磁盘。上传端点没有鉴权，这是唯一的守门人。
    """
    original_name = Path(file.filename or "uploaded-media").name
    max_bytes = settings.max_upload_mb * 1024 * 1024
    subtitle_limit = is_subtitle_file(original_name) and MAX_SUBTITLE_BYTES < max_bytes
    if subtitle_limit:
        max_bytes = MAX_SUBTITLE_BYTES
    target_dir = settings.media_dir / task_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / original_name
    written = 0
    try:
        with target.open("wb") as output:
            while chunk := file.file.read(UPLOAD_CHUNK_BYTES):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail="字幕超过 8 MiB，请拆分后导入。" if subtitle_limit else
                               f"文件超过 {settings.max_upload_mb} MB 上限，请裁剪后再上传。",
                    )
                output.write(chunk)
    except BaseException:
        # 含 HTTPException 与客户端中途断开；半成品一律不留。
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


app.include_router(create_study_router(
    get_store=lambda: task_store, get_settings=lambda: settings, owned_task=_owned_task,
    client_id=_task_owner_from_header, media_client_id=_task_owner_from_media_request,
    resolve_media_path=_resolve_media_path,
    fetch_source_video=lambda task: _ensure_source_video(task, _resolve_media_path(task)),
    is_video_extension=_is_video_extension,
    client_cookie_name=CLIENT_COOKIE_NAME,
))
app.include_router(create_projects_router(
    get_store=lambda: task_store, get_settings=lambda: settings,
    owner_id=_task_owner_from_header, client_id=_client_id_from_header,
))
app.include_router(create_mcp_router(
    get_store=lambda: task_store, get_queue=lambda: task_queue,
))
