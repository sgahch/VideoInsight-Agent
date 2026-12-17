from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


if not _bool_env("PYTHON_DOTENV_DISABLED", False):
    load_dotenv()


@dataclass(frozen=True)
class Settings:
    mock_mode: bool = _bool_env("VIDEOINSIGHT_MOCK_MODE", True)
    tmp_dir: Path = Path(os.getenv("VIDEOINSIGHT_TMP_DIR", "data/tmp"))
    results_dir: Path = Path(os.getenv("VIDEOINSIGHT_RESULTS_DIR", "data/results"))
    media_dir: Path = Path(os.getenv("VIDEOINSIGHT_MEDIA_DIR", "media"))
    db_path: Path = Path(os.getenv("VIDEOINSIGHT_DB_PATH", "data/videoinsight.db"))
    asr_provider: str = os.getenv("ASR_PROVIDER", "paraformer")
    asr_require_timestamps: bool = True
    asr_free_only: bool = _bool_env("ASR_FREE_ONLY", False)
    groq_free_tier_confirmed: bool = _bool_env("GROQ_FREE_TIER_CONFIRMED", False)
    asr_timeout_seconds: int = int(os.getenv("ASR_TIMEOUT_SECONDS", "180"))
    asr_task_timeout_seconds: int = int(os.getenv("ASR_TASK_TIMEOUT_SECONDS", "3600"))
    siliconflow_api_key: str | None = field(default=os.getenv("SILICONFLOW_API_KEY") or None, repr=False)
    siliconflow_asr_model: str = os.getenv("SILICONFLOW_ASR_MODEL", "FunAudioLLM/SenseVoiceSmall")
    siliconflow_pricing_cache_seconds: int = int(os.getenv("SILICONFLOW_PRICING_CACHE_SECONDS", "300"))
    siliconflow_asr_chunk_seconds: int = int(os.getenv("SILICONFLOW_ASR_CHUNK_SECONDS", "180"))
    siliconflow_asr_max_workers: int = int(os.getenv("SILICONFLOW_ASR_MAX_WORKERS", "4"))
    siliconflow_asr_upload_format: str = os.getenv("SILICONFLOW_ASR_UPLOAD_FORMAT", "mp3").strip().lower()
    siliconflow_asr_mp3_bitrate: str = os.getenv("SILICONFLOW_ASR_MP3_BITRATE", "32k").strip()
    asr_shared_siliconflow_enabled: bool = _bool_env("ASR_SHARED_SILICONFLOW_ENABLED", False)
    asr_shared_fallback_api_key: str | None = field(default=None, repr=False)
    qwen_asr_api_key: str | None = field(default=os.getenv("QWEN_ASR_API_KEY") or None, repr=False)
    qwen_asr_authorized: bool = _bool_env("QWEN_ASR_AUTHORIZED", False)
    qwen_asr_chunk_seconds: int = int(os.getenv("QWEN_ASR_CHUNK_SECONDS", "60"))
    qwen_asr_min_interval_seconds: float = float(os.getenv("QWEN_ASR_MIN_INTERVAL_SECONDS", "0.0"))
    qwen_fallback_authorized: bool = _bool_env("QWEN_FALLBACK_AUTHORIZED", False)
    asr_authorization_check: Callable[[], tuple[bool, bool]] | None = field(default=None, repr=False, compare=False)
    cloudflare_account_id: str = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    cloudflare_api_token: str | None = field(default=os.getenv("CLOUDFLARE_API_TOKEN") or None, repr=False)
    faster_whisper_model_path: str = os.getenv("FASTER_WHISPER_MODEL_PATH", "")
    speaker_model_dir: str = os.getenv("VIDEOINSIGHT_SPEAKER_MODEL_DIR", "")
    offline_asr_device: str = os.getenv("FASTER_WHISPER_DEVICE", "auto")
    offline_asr_cuda_library_path: str = os.getenv("FASTER_WHISPER_CUDA_LIBRARY_PATH", "")
    offline_asr_cpu_threads: int = int(os.getenv("FASTER_WHISPER_CPU_THREADS", "0"))
    offline_asr_beam_size: int = int(os.getenv("FASTER_WHISPER_BEAM_SIZE", "1"))
    offline_asr_best_of: int = int(os.getenv("FASTER_WHISPER_BEST_OF", "1"))
    offline_asr_temperature: float = float(os.getenv("FASTER_WHISPER_TEMPERATURE", "0.0"))
    offline_asr_vad_filter: bool = _bool_env("FASTER_WHISPER_VAD_FILTER", True)
    offline_asr_language: str = os.getenv("FASTER_WHISPER_LANGUAGE", "").strip()
    image_ocr_python: str = os.getenv('IMAGE_OCR_PYTHON', '')
    image_ocr_timeout_seconds: int = int(os.getenv('IMAGE_OCR_TIMEOUT_SECONDS', '1800'))
    groq_api_key: str | None = field(default=os.getenv("GROQ_API_KEY") or None, repr=False)
    groq_proxy_url: str | None = field(default=os.getenv("GROQ_PROXY_URL") or None, repr=False)
    groq_asr_model: str = os.getenv("GROQ_ASR_MODEL", "whisper-large-v3-turbo")
    groq_asr_chunk_seconds: int = int(os.getenv("GROQ_ASR_CHUNK_SECONDS", "300"))
    groq_asr_max_workers: int = int(os.getenv("GROQ_ASR_MAX_WORKERS", "2"))
    groq_asr_global_workers: int = int(os.getenv("GROQ_ASR_GLOBAL_WORKERS", "2"))
    groq_asr_requests_per_minute: int = int(os.getenv("GROQ_ASR_REQUESTS_PER_MINUTE", "18"))
    dashscope_api_key: str | None = os.getenv("DASHSCOPE_API_KEY") or None
    dashscope_workspace_id: str | None = os.getenv("DASHSCOPE_WORKSPACE_ID") or None
    dashscope_asr_model: str = os.getenv("DASHSCOPE_ASR_MODEL", "paraformer-realtime-v2")
    dashscope_asr_chunk_threshold_seconds: int = int(
        # 短音频也走并发分片，避免一次 ASR 请求的固定排队/上传开销
        # 把 2~3 分钟视频的实时倍速压到 2x 左右。
        os.getenv("DASHSCOPE_ASR_CHUNK_THRESHOLD_SECONDS", "120")
    )
    dashscope_asr_chunk_seconds: int = int(os.getenv("DASHSCOPE_ASR_CHUNK_SECONDS", "120"))
    dashscope_asr_max_workers: int = int(os.getenv("DASHSCOPE_ASR_MAX_WORKERS", "8"))
    dashscope_asr_global_workers: int = int(os.getenv("DASHSCOPE_ASR_GLOBAL_WORKERS", "8"))
    # 抖音「转写」下载时请求的画质档位。转写只需要音轨，视频画质高低不影响识别
    # 质量，但直接影响下载体积与耗时——默认取低档（480p）可大幅缩短总耗时。
    # 设为 1080p 即恢复原行为；「下载源视频」功能不受此影响，恒用 1080p。
    douyin_audio_ratio: str = os.getenv("DOUYIN_AUDIO_RATIO", "480p")
    llm_provider: str = os.getenv("LLM_PROVIDER", "mock")
    deepseek_api_key: str | None = os.getenv("DEEPSEEK_API_KEY") or None
    openai_api_key: str | None = os.getenv("OPENAI_API_KEY") or None
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    llm_model: str = os.getenv("LLM_MODEL", "deepseek-flash")
    # 服务端默认接口协议：chat_completions（默认）/ responses / messages
    llm_protocol: str = os.getenv("LLM_PROTOCOL", "chat_completions")
    ytdlp_cookies_file: Path | None = (
        Path(os.environ["YTDLP_COOKIES_FILE"]) if os.getenv("YTDLP_COOKIES_FILE") else None
    )
    ytdlp_cookies_from_browser: str | None = os.getenv("YTDLP_COOKIES_FROM_BROWSER") or None
    local_https_origin: str | None = os.getenv("VIDEOINSIGHT_LOCAL_HTTPS_ORIGIN") or None
    cookie_login_mode: str = os.getenv("COOKIE_LOGIN_MODE", "auto")
    cookie_qr_browser_url: str | None = field(default=os.getenv("COOKIE_QR_BROWSER_URL") or None, repr=False)
    # MediaCrawler-backed background jobs use our authenticated comment service.
    # The legacy file/API adapters below remain available for imported samples.
    media_crawler_api_url: str | None = os.getenv("MEDIA_CRAWLER_API_URL") or None
    comment_crawler_url: str | None = os.getenv("COMMENT_CRAWLER_URL") or None
    comment_crawler_token: str | None = os.getenv("COMMENT_CRAWLER_TOKEN") or None
    # Optional legacy adapter: read MediaCrawler's exported comment files.
    media_crawler_output_dir: Path | None = (
        Path(os.environ["MEDIA_CRAWLER_OUTPUT_DIR"]) if os.getenv("MEDIA_CRAWLER_OUTPUT_DIR") else None
    )
    # ---- 上传与产物回收 ----
    # 单个上传文件的大小上限。必须有限制：上传端点无鉴权，没有上限时一个请求
    # 就能写满磁盘。默认 2048 MB，足够放下长视频。
    max_upload_mb: int = int(os.getenv("VIDEOINSIGHT_MAX_UPLOAD_MB", "2048"))
    upload_chunk_bytes: int = int(os.getenv("VIDEOINSIGHT_UPLOAD_CHUNK_BYTES", "4194304"))
    upload_retention_hours: int = int(os.getenv("VIDEOINSIGHT_UPLOAD_RETENTION_HOURS", "24"))
    max_pending_uploads: int = int(os.getenv("VIDEOINSIGHT_MAX_PENDING_UPLOADS", "4"))
    # 隔离产物的回收周期；<=0 关闭周期性回收（启动时的一次性回收仍会执行）。
    cleanup_interval_hours: int = int(os.getenv("VIDEOINSIGHT_CLEANUP_INTERVAL_HOURS", "6"))
    # 同时执行的长任务上限。刻意有界：一个视频任务动辄十几分钟，不限并发会
    # 打满带宽/磁盘，也会撞 ASR 与 LLM 的配额。
    max_concurrent_tasks: int = int(os.getenv("VIDEOINSIGHT_MAX_CONCURRENT_TASKS", "4"))
    core_task_workers: int = int(os.getenv("VIDEOINSIGHT_TASK_CORE_WORKERS", "2"))
    task_queue_capacity: int = int(os.getenv("VIDEOINSIGHT_TASK_QUEUE_CAPACITY", "32"))
    # 共享访问令牌。未设置（默认）时不做任何鉴权校验，本地行为与之前一致；
    # 设置后除 /、/static、/health、/auth/session 外的所有请求都必须带令牌。
    auth_token: str | None = os.getenv("VIDEOINSIGHT_AUTH_TOKEN") or None
    auth_username: str = os.getenv("VIDEOINSIGHT_AUTH_USERNAME", "ynchen")
    auth_password_hash: str | None = os.getenv("VIDEOINSIGHT_AUTH_PASSWORD_HASH") or None
    auth_session_secret: str = os.getenv("VIDEOINSIGHT_SESSION_SECRET") or secrets.token_urlsafe(48)
    registration_enabled: bool = _bool_env("VIDEOINSIGHT_REGISTRATION_ENABLED", False)
    smtp_host: str = os.getenv("VIDEOINSIGHT_SMTP_HOST", "smtp.qq.com")
    smtp_port: int = int(os.getenv("VIDEOINSIGHT_SMTP_PORT", "465"))
    smtp_username: str | None = field(default=os.getenv("VIDEOINSIGHT_SMTP_USERNAME") or None, repr=False)
    smtp_password: str | None = field(default=os.getenv("VIDEOINSIGHT_SMTP_PASSWORD") or None, repr=False)
    auth_trusted_proxy_ips: str = os.getenv("VIDEOINSIGHT_TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    # 任务记录的保留时长；<=0（默认）表示不按时间淘汰历史，只回收孤儿目录。
    # 刻意默认关闭：静默删除用户的历史记录比占点磁盘更糟。
    task_retention_hours: int = int(os.getenv("VIDEOINSIGHT_TASK_RETENTION_HOURS", "0"))

    @property
    def offline_asr_model(self) -> str:
        prefix = "models--Systran--faster-whisper-"
        for part in Path(self.faster_whisper_model_path).parts:
            if part.startswith(prefix):
                return f"{part.removeprefix(prefix)}-int8"
        return "base-int8"

    @property
    def asr_model(self) -> str:
        if self.asr_provider == "siliconflow_qwen": return "Qwen/Qwen3-ASR-1.7B"
        if self.asr_provider == "siliconflow": return self.siliconflow_asr_model
        if self.asr_provider == "cloudflare": return "@cf/openai/whisper-large-v3-turbo"
        if self.asr_provider == "faster_whisper": return self.offline_asr_model
        return self.groq_asr_model if self.asr_provider.strip().lower() == "groq" else self.dashscope_asr_model

    @property
    def asr_global_workers(self) -> int:
        if self.asr_provider in ("faster_whisper", "siliconflow", "cloudflare", "siliconflow_qwen"): return 1
        value = self.groq_asr_global_workers if self.asr_provider.strip().lower() == "groq" else self.dashscope_asr_global_workers
        return max(1, value)

    def ensure_dirs(self) -> None:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


settings = Settings()
