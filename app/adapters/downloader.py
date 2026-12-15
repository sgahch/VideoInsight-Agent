from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from time import sleep
from uuid import uuid4

import httpx

from app.adapters.audio import resolve_ffmpeg
from app.adapters.bilibili import BilibiliSubtitle, is_bilibili_video_url, resolve_bilibili_info, resolve_bilibili_subtitle
from app.config import Settings, settings
from app.account_auth import account_owner
from app.cookies import (
    cookie_logout_path,
    cookie_platform_for_media,
    is_douyin_share_domain,
    netscape_cookie_header,
    normalize_cookie_upload,
    normalize_platform_netscape,
    summarize_cookie_file,
    summarize_cookie_text,
)
from app.errors import ExternalDependencyError, WorkflowError
from app.media_urls import canonical_media_url, media_hostname, media_platform, resolve_local_douyin_short_url
from app.task_control import execution_registry, terminate_process_tree
from app.url_safety import PublicOnlyTransport, UnsafeURL
from crawler_service.credentials import CredentialError, CredentialStore


LOGGER = logging.getLogger(__name__)
DOWNLOAD_RETRY_COUNT = 3
# yt-dlp 单次尝试的超时上限（重试由 _run_yt_dlp_with_cookie_recovery 负责，
# 但超时不重试：4 次 × 30 分钟会把一个线程池工人占满两小时）。
DOWNLOAD_TIMEOUT_SECONDS = 1800


def _media_get(url: str, **kwargs) -> httpx.Response:
    if not account_owner():
        return httpx.get(url, **kwargs)
    kwargs.pop("trust_env", None)
    try:
        with httpx.Client(transport=PublicOnlyTransport(), trust_env=False) as client:
            return client.get(url, **kwargs)
    except UnsafeURL as exc:
        raise WorkflowError("已阻止访问非公网视频地址。") from exc


@contextmanager
def _media_stream(method: str, url: str, **kwargs):
    if not account_owner():
        with httpx.stream(method, url, **kwargs) as response:
            yield response
        return
    kwargs.pop("trust_env", None)
    try:
        with httpx.Client(transport=PublicOnlyTransport(), trust_env=False) as client:
            with client.stream(method, url, **kwargs) as response:
                yield response
    except UnsafeURL as exc:
        raise WorkflowError("已阻止访问非公网视频地址。") from exc


@dataclass(frozen=True)
class DownloadedMedia:
    audio_path: Path | None
    title: str | None
    author: str | None
    duration: float | None
    source_url: str
    source_kind: str = 'video'
    image_count: int = 0
    image_sources: tuple[tuple[str, ...], ...] = ()


class MockDownloader:
    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir

    def download_audio(self, url: str, task_id: str) -> DownloadedMedia:
        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        audio_path = task_dir / "mock-audio.txt"
        audio_path.write_text("mock audio placeholder", encoding="utf-8")
        return DownloadedMedia(
            audio_path=audio_path,
            title="Mock 视频：AI 面试复盘示例",
            author="VideoInsight Demo",
            duration=180,
            source_url=url,
        )


class YtDlpDownloader:
    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir

    def get_bilibili_subtitle(self, url: str, task_id: str) -> BilibiliSubtitle | None:
        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        with _task_cookie_file(url, task_dir) as cookies_file:
            return resolve_bilibili_subtitle(url, ["--cookies", str(cookies_file)] if cookies_file else [])

    def download_audio(self, url: str, task_id: str) -> DownloadedMedia:
        url = normalize_url(url)
        yt_dlp_command = self._yt_dlp_command()
        if yt_dlp_command is None:
            raise ExternalDependencyError("未找到 yt-dlp 命令，请先安装依赖：pip install -r requirements.txt")

        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        output_template = str(task_dir / "%(id)s.%(ext)s")
        ffmpeg = resolve_ffmpeg()

        cmd_base = [
            *yt_dlp_command,
            "--ignore-config",
            "-f",
            "bestaudio/best",
            "-x",
            "--audio-format",
            "mp3",
            # 下载页经常包含推荐作品；明确只处理提交的单条链接，避免额外解析。
            "--no-playlist",
            # 元数据由 --print-json 返回，无需再落一份 .info.json 并重复写盘。
            "--no-write-info-json",
            "--print-json",
            "--ffmpeg-location",
            ffmpeg,
            "-o",
            output_template,
        ]
        with _task_cookie_file(url, task_dir) as cookies_file:
            cookie_args = ["--cookies", str(cookies_file)] if cookies_file else []
            completed = _run_yt_dlp_with_cookie_recovery(
                lambda: [*cmd_base, *cookie_args, *self._input_args(url, task_dir, None, cookie_args=cookie_args)],
                refresh_browser=False,
                task_id=task_id,
            )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip()
            LOGGER.warning("yt-dlp audio download failed (exit %s)", completed.returncode)
            raise WorkflowError(
                f"视频下载失败：{friendly_download_error(detail, cookies_configured=bool(cookie_args), include_detail=not cookie_args)}"
            )

        metadata = self._parse_metadata(completed.stdout)
        audio_candidates = sorted(task_dir.glob("*.mp3"))
        if not audio_candidates:
            raise WorkflowError("视频下载完成，但没有找到导出的 MP3 音频文件。")

        return DownloadedMedia(
            audio_path=audio_candidates[0],
            title=metadata.get("title"),
            author=metadata.get("uploader") or metadata.get("channel"),
            duration=metadata.get("duration"),
            source_url=url,
        )

    def download_video(self, url: str, task_id: str) -> Path:
        """按需下载完整视频（含画面），合并为 mp4，返回文件路径。

        用于链接任务只保存了音频（mp3）时的"源视频下载"：
        与 download_audio 共用 cookies / ffmpeg 配置。
        """
        url = normalize_url(url)
        yt_dlp_command = self._yt_dlp_command()
        if yt_dlp_command is None:
            raise ExternalDependencyError("未找到 yt-dlp 命令，请先安装依赖：pip install -r requirements.txt")

        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        output_template = str(task_dir / "%(id)s.video.%(ext)s")
        ffmpeg = resolve_ffmpeg()

        cmd_base = [
            *yt_dlp_command,
            "--ignore-config",
            "-f",
            "bv*+ba/b",
            "--merge-output-format",
            "mp4",
            "--no-playlist",
            "--ffmpeg-location",
            ffmpeg,
            "-o",
            output_template,
        ]
        with _task_cookie_file(url, task_dir) as cookies_file:
            cookie_args = ["--cookies", str(cookies_file)] if cookies_file else []
            completed = _run_yt_dlp_with_cookie_recovery(
                lambda: [*cmd_base, *cookie_args, *self._input_args(url, task_dir, None, cookie_args=cookie_args)],
                refresh_browser=False,
                task_id=task_id,
            )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip()
            LOGGER.warning("yt-dlp video download failed (exit %s)", completed.returncode)
            raise WorkflowError(
                f"源视频下载失败：{friendly_download_error(detail, cookies_configured=bool(cookie_args), include_detail=not cookie_args)}"
            )

        candidates = sorted(task_dir.glob("*.video.mp4"))
        if not candidates:
            raise WorkflowError("源视频下载完成，但没有生成 mp4 文件。")
        return candidates[0]

    @staticmethod
    def _input_args(url: str, task_dir: Path, cookies_file: Path | None, *, cookie_args: list[str] | None = None) -> list[str]:
        if account_owner():
            try:
                url = canonical_media_url(url, resolve_short=True)
            except (UnsafeURL, httpx.HTTPError) as exc:
                raise WorkflowError(f"视频链接无法安全解析：{exc}") from exc
        if not is_bilibili_video_url(url):
            return [url]
        info = resolve_bilibili_info(url, cookie_args if cookie_args is not None else _cookie_args(cookies_file, task_dir))
        info_file = task_dir / ".bilibili-source.json"
        info_file.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        # B 站 CDN 可能拒绝整文件 GET（567），但接受 Range；先测候选节点，
        # 再以分块请求完整下载。重试时重新解析，避免复用已过期的签名地址。
        return [
            "--http-chunk-size", "1M", "--check-formats",
            "--retries", "2", "--fragment-retries", "2",
            "--socket-timeout", "15", "--abort-on-unavailable-fragments",
            "--load-info-json", str(info_file),
        ]

    @staticmethod
    def _yt_dlp_command() -> list[str] | None:
        executable = shutil.which("yt-dlp")
        if executable:
            return [executable]
        if find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
        return None

    @staticmethod
    def _parse_metadata(stdout: str) -> dict:
        """从 yt-dlp 的 JSON 输出取元数据，避免额外读写 info.json。"""
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        return {}


class KuaishouDownloader:
    """快手下载器：通过移动端分享页解析视频直链，不依赖 yt-dlp。

    背景：yt-dlp 当前版本没有快手 extractor，且快手网页版不暴露视频直链。
    真视频的 mp4 直链藏在移动端页面（v.m.chenzhongtech.com / m.gifshow.com）
    的 mainMvUrls 字段中；图文帖（BROWSE_SLIDE_PHOTO）没有该字段，
    会给出友好提示，引导走上传分析兜底。
    """

    MOBILE_UA = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    )

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir

    def download_audio(self, url: str, task_id: str) -> DownloadedMedia:
        photo_id = self._resolve_photo_id(url)
        mp4_url, title, author = self._extract_media(photo_id)
        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        audio_path = task_dir / f"kuaishou-{photo_id}.mp4"
        self._download_mp4(mp4_url, audio_path)
        return DownloadedMedia(
            audio_path=audio_path,
            title=title,
            author=author,
            duration=None,
            source_url=url,
        )

    def _resolve_photo_id(self, url: str) -> str:
        value = url.strip()
        if account_owner():
            try:
                value = canonical_media_url(value, resolve_short=True)
            except (UnsafeURL, httpx.HTTPError) as exc:
                raise WorkflowError(f"快手链接无法安全解析：{exc}") from exc
            match = re.fullmatch(r"https://www\.kuaishou\.com/short-video/([A-Za-z0-9]{1,64})", value)
            if match:
                return match[1]
            raise WorkflowError("无法从快手分享链接解析作品编号，请确认链接有效。")
        if re.fullmatch(r"[0-9A-Za-z]{10,}", value):
            return value
        try:
            response = _media_get(
                value,
                follow_redirects=True,
                timeout=20,
                headers={"User-Agent": self.MOBILE_UA},
                trust_env=False,
            )
        except httpx.HTTPError as exc:
            raise WorkflowError(f"快手链接无法访问：{exc}") from exc
        match = re.search(r"photoId=([0-9A-Za-z]+)", str(response.url))
        if match:
            return match.group(1)
        raise WorkflowError("无法从快手分享链接解析 photoId，请确认链接有效。")

    def _extract_media(self, photo_id: str) -> tuple[str, str | None, str | None]:
        _, credential = _managed_download_cookie(settings, "ks")
        if credential:
            official_page = f"https://www.kuaishou.com/short-video/{photo_id}"
            header = netscape_cookie_header(credential, official_page)
            if header:
                try:
                    authorized = _media_get(official_page, timeout=15, follow_redirects=False,
                                            headers={"User-Agent": self.MOBILE_UA, "Cookie": header}, trust_env=False)
                    if authorized.status_code == 200 and '"mainMvUrls"' in authorized.text:
                        return self._media_from_page(authorized.text)
                except (httpx.HTTPError, WorkflowError):
                    pass  # The legacy share page remains a public, uncredentialed fallback.
        try:
            page = _media_get(
                f"https://v.m.chenzhongtech.com/fw/photo/{photo_id}",
                timeout=25,
                headers={"User-Agent": self.MOBILE_UA},
                trust_env=False,
            )
        except httpx.HTTPError as exc:
            raise WorkflowError(f"快手页面获取失败：{exc}") from exc
        if page.status_code != 200:
            raise WorkflowError(f"快手页面返回异常状态码：{page.status_code}")
        return self._media_from_page(page.text)

    def _media_from_page(self, html: str) -> tuple[str, str | None, str | None]:
        match = re.search(r'"mainMvUrls"\s*:\s*(\[[^\]]+\])', html)
        if not match:
            raise WorkflowError(
                "该快手作品没有可解析的视频直链（可能为图文帖）。"
                "请改用上传文件分析：在 App 中下载该作品后使用“上传分析”。"
            )
        try:
            items = json.loads(match.group(1).encode().decode("unicode_escape"))
        except json.JSONDecodeError as exc:
            raise WorkflowError(f"快手视频信息解析失败：{exc}") from exc
        url = next((item.get("url") for item in items if item.get("url")), None)
        if not url:
            raise WorkflowError("快手视频信息中未找到可用的直链。")
        return url, self._page_text_field(html, "caption"), (
            self._page_text_field(html, "userName")
            or self._page_text_field(html, "user_name")
        )

    @staticmethod
    def _page_text_field(html: str, key: str) -> str | None:
        match = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
        if not match:
            return None
        try:
            return match.group(1).encode().decode("unicode_escape")
        except UnicodeError:
            return match.group(1)

    def _download_mp4(self, url: str, target: Path) -> None:
        try:
            with _media_stream(
                "GET",
                url,
                timeout=120,
                headers={"User-Agent": self.MOBILE_UA},
                follow_redirects=True,
                trust_env=False,
            ) as response:
                response.raise_for_status()
                with target.open("wb") as output:
                    for chunk in response.iter_bytes(chunk_size=1 << 16):
                        output.write(chunk)
        except httpx.HTTPError as exc:
            raise WorkflowError(f"快手视频下载失败：{exc}") from exc


def is_kuaishou_url(url: str) -> bool:
    return media_platform(url) == "kuaishou"


class DouyinShareDownloader:
    """抖音下载器：解析 m.douyin.com 移动分享页 SSR 数据，直接下载无水印 mp4。

    背景：yt-dlp 的抖音 extractor 走 www.douyin.com/aweme/v1/web/aweme/detail/，
    该接口已强制 a_bogus 签名校验（yt-dlp 至 2026.08.19 未实现，源码仅留 TODO），
    即使 cookies 齐全也一律 403，报 "Fresh cookies (not necessarily logged in)
    are needed"——重登录/换 cookies 都无效。

    实测可行的通道：m.douyin.com/share/video/<id> 的 SSR 页面只要请求带 ttwid
    cookie，就会把完整视频数据内嵌进 window._ROUTER_DATA（item_list[0].video.
    play_addr.uri），再用 uri 拼经典直链 aweme.snssdk.com/aweme/v1/play/
    302 到 douyinvod CDN 拿无水印 mp4。与其他登录态 cookies 无关。
    """

    MOBILE_UA = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    )
    SHARE_PAGE_URL = "https://m.douyin.com/share/video/{video_id}/"
    PLAY_URL = "https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio={ratio}&line=0"
    # 「下载源视频」用原画质；转写只取音轨，画质不影响识别，故用 douyin_audio_ratio。
    DEFAULT_VIDEO_RATIO = "1080p"
    _ROUTER_DATA_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*", re.S)
    _SHARE_FETCH_ATTEMPTS = 3
    # CDN 偶发返回几十字节的风控占位内容；小于该阈值一律视为失败并重试。
    _MIN_VIDEO_BYTES = 10_000
    _DOWNLOAD_ATTEMPTS_PER_URL = 2

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir

    def download_audio(self, url: str, task_id: str) -> DownloadedMedia:
        video_id = self._resolve_video_id(url)
        item = self._fetch_item(video_id)
        task_dir = self.tmp_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        image_audio = self._is_image_post_audio(item)
        play_addr = (item.get('video') or {}).get('play_addr') or {}
        extension = Path(urlsplit(play_addr.get('uri') or '').path).suffix.lower() if image_audio else '.mp4'
        audio_path = task_dir / f"douyin-{video_id}{extension}"
        # 转写只需要音轨：用低画质档位（默认 480p）大幅减少下载体积与耗时。
        if item.get('images') and not (play_addr.get('uri') or play_addr.get('url_list')):
            audio_path = None
        else:
            self._download_mp4(item, audio_path, ratio=self._audio_ratio())
        duration_ms = (item.get("video") or {}).get("duration")
        return DownloadedMedia(
            audio_path=audio_path,
            title=item.get("desc"),
            author=(item.get("author") or {}).get("nickname"),
            duration=round(duration_ms / 1000, 1) if duration_ms else (item.get('music') or {}).get('duration') if image_audio else None,
            source_url=url,
            source_kind='image_post_audio' if image_audio else 'video',
            image_count=len(item.get('images') or []),
            image_sources=tuple(tuple(image.get('url_list') or image.get('download_url_list') or [])
                                for image in (item.get('images') or [])),
        )

    def download_video(self, url: str, task_id: str) -> Path:
        """获取原画质源视频，下载成功后再发布缓存。"""
        task_dir = self.tmp_dir / task_id
        staged: Path | None = None
        try:
            # 一个任务对应一个链接，缓存命中时无需再次解析分享短链。
            for cached in sorted(task_dir.glob("*.video.mp4")):
                if cached.is_file() and cached.stat().st_size >= self._MIN_VIDEO_BYTES:
                    return cached

            video_id = self._resolve_video_id(url)
            task_dir.mkdir(parents=True, exist_ok=True)
            target = task_dir / f"{video_id}.video.mp4"
            item = self._fetch_item(video_id)
            if self._is_image_post_audio(item):
                raise WorkflowError('这是图文作品，平台仅提供图片和配乐，没有可下载的源视频。请使用音轨下载。')
            staged = task_dir / f"{video_id}.{uuid4().hex}.part"
            self._download_mp4(item, staged, ratio=self.DEFAULT_VIDEO_RATIO)
            staged.replace(target)
            return target
        except OSError as exc:
            raise WorkflowError("无法保存抖音源视频，请检查磁盘空间和目录权限后重试。") from exc
        finally:
            if staged is not None:
                _best_effort_unlink(staged)

    @staticmethod
    def _is_image_post_audio(item: dict) -> bool:
        uri = ((item.get('video') or {}).get('play_addr') or {}).get('uri') or ''
        return bool(item.get('images') and media_hostname(uri)
                    and Path(urlsplit(uri).path).suffix.lower() in ('.mp3', '.m4a', '.aac', '.wav'))

    def _resolve_video_id(self, url: str) -> str:
        """从任意抖音分享形态解析视频 ID（短链在 normalize_url 内部解析）。"""
        value = normalize_url(url.strip())
        for pattern in _DOUYIN_ITEM_PATTERNS:
            match = pattern.search(value)
            if match:
                return match.group(1)
        raise WorkflowError("无法从抖音链接解析视频 ID，请确认分享链接是否完整。")

    def _fetch_item(self, video_id: str) -> dict:
        share_page = self.SHARE_PAGE_URL.format(video_id=video_id)
        cookie_header = self._douyin_cookie_header(share_page)
        if not any(cookie.strip().startswith("ttwid=") for cookie in cookie_header.split(";")):
            raise WorkflowError(
                "缺少抖音 Cookies（ttwid），无法读取移动分享页。"
                "请在「平台 Cookies 授权」更新抖音 Cookie 后重试。"
            )
        last_issue = ""
        for attempt in range(self._SHARE_FETCH_ATTEMPTS):
            try:
                response = _media_get(
                    share_page,
                    headers={
                        "User-Agent": self.MOBILE_UA,
                        "Cookie": cookie_header,
                        "Referer": "https://www.douyin.com/",
                    },
                    follow_redirects=True,
                    timeout=25,
                    trust_env=False,
                )
            except httpx.HTTPError as exc:
                last_issue = f"分享页暂时无法访问（{type(exc).__name__}）"
            else:
                if response.status_code == 429:
                    raise WorkflowError("抖音限制了当前访问频率（HTTP 429），请稍后重试，或减少同时提交的抖音任务。")
                if response.status_code in (401, 403):
                    raise WorkflowError(
                        f"抖音拒绝读取分享页（HTTP {response.status_code}）。"
                        "请在浏览器中打开原链接，按提示完成登录或验证，再更新平台 Cookies 后重试。"
                    )
                if response.status_code == 200:
                    html = response.text
                    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
                    if title and any(word in title.group(1) for word in ("验证码", "安全验证", "访问验证")):
                        raise WorkflowError(
                            "抖音要求安全验证。请在浏览器中打开原链接并手动完成验证，"
                            "再更新平台 Cookies 后重试，或上传本地视频分析。"
                        )
                    item = self._item_from_share_page(html, video_id)
                    if item is not None:
                        return item
                    last_issue = "分享页未完整返回视频数据"
                elif 500 <= response.status_code < 600 or response.status_code in (408, 425):
                    last_issue = f"分享页暂时不可用（HTTP {response.status_code}）"
                else:
                    raise WorkflowError(f"抖音分享页返回异常状态码：{response.status_code}")
            LOGGER.warning(
                "抖音分享页读取失败：video_id=%s，尝试 %s/%s：%s",
                video_id, attempt + 1, self._SHARE_FETCH_ATTEMPTS, last_issue,
            )
            if attempt + 1 < self._SHARE_FETCH_ATTEMPTS:
                sleep(attempt + 1)
        raise WorkflowError(
            f"抖音{last_issue}（已尝试 {self._SHARE_FETCH_ATTEMPTS} 次）。"
            "可能是临时访问限制或页面加载异常，并不一定是作品失效。"
            "请稍后重试；若浏览器提示登录或验证，请先完成验证并更新平台 Cookies，"
            "也可上传本地视频分析。"
        )

    def _item_from_share_page(self, html: str, video_id: str) -> dict | None:
        match = self._ROUTER_DATA_RE.search(html)
        if not match:
            return None
        try:
            # Decode only the JSON value; scripts may continue after the assignment.
            data, _ = json.JSONDecoder().raw_decode(html, match.end())
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("loaderData"), dict):
            return None
        for value in data["loaderData"].values():
            if not isinstance(value, dict):
                continue
            info = value.get("videoInfoRes")
            if not isinstance(info, dict):
                continue
            item_list = info.get("item_list")
            if not isinstance(item_list, list):
                continue
            for item in item_list:
                if isinstance(item, dict) and (
                    not item.get("aweme_id") or str(item["aweme_id"]) == video_id
                ):
                    return item
        raise WorkflowError(
            "抖音分享页未返回视频数据：作品可能已删除、设为私密或被临时风控。"
            "请稍后重试，或改用上传本地视频分析。"
        )

    def _douyin_cookie_header(self, url: str | None = None) -> str:
        """读取当前账号授权，只向抖音分享页发送对应域的 Cookie。

        分享页数据只依赖 ttwid；发送其余同名 cookie 无害，但 365yg/amemv 等
        第三方域的 cookie 一律不发送。
        """
        managed, text = _managed_download_cookie(settings, "dy")
        if managed:
            if not text:
                return ""
            target = url or "https://www.douyin.com/"
            scoped = netscape_cookie_header(text, target)
            if not is_douyin_share_domain(media_hostname(target) or ""):
                return scoped
            if any(cookie.strip().startswith("ttwid=") for cookie in scoped.split(";")):
                return scoped
            # The official mobile share page uses this anonymous visitor marker.
            # Account/session cookies keep their original domain and path.
            visitor = next((cookie.strip() for cookie in netscape_cookie_header(text, "https://www.douyin.com/").split(";")
                            if cookie.strip().startswith("ttwid=")), "")
            return "; ".join(part for part in (scoped, visitor) if part)
        text = shared_douyin_cookie_text(settings, for_download=True)
        if text is None:
            cookies_file = resolve_cookies_file(settings)
            if cookies_file is None:
                return ""
            try:
                text = cookies_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""
        pairs: dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip().removeprefix("#HttpOnly_")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, name, value = parts[0], parts[5], parts[6]
            if not is_douyin_share_domain(domain):
                continue
            pairs.setdefault(name, value)
        return "; ".join(f"{name}={value}" for name, value in pairs.items())

    def _audio_ratio(self) -> str:
        """转写只需音轨，用低画质档位换下载体积（默认 480p）。"""
        return (settings.douyin_audio_ratio or self.DEFAULT_VIDEO_RATIO).strip()

    def _download_mp4(self, item: dict, target: Path, ratio: str | None = None) -> None:
        play_addr = (item.get("video") or {}).get("play_addr") or {}
        uri = play_addr.get("uri")
        url_list = [u for u in (play_addr.get("url_list") or []) if u]
        if not uri and not url_list:
            raise WorkflowError("该抖音作品没有可下载的视频流（可能为图文笔记），请改用上传文件分析。")

        ratio = ratio or self.DEFAULT_VIDEO_RATIO
        candidates: list[str] = []
        if uri:
            if media_hostname(uri):
                candidates.append(uri)
            else:
                candidates.append(self.PLAY_URL.format(uri=uri, ratio=ratio))
            # 指定画质不可用时先退回原画质，再不行才用带水印直链：
            # 避免「低画质不存在」直接把任务带崩。
            if not media_hostname(uri) and ratio != self.DEFAULT_VIDEO_RATIO:
                candidates.append(self.PLAY_URL.format(uri=uri, ratio=self.DEFAULT_VIDEO_RATIO))
        candidates += url_list  # playwm 直链做兜底（带水印但可用）
        errors: list[str] = []
        for candidate in candidates:
            for attempt in range(self._DOWNLOAD_ATTEMPTS_PER_URL):
                try:
                    self._download_candidate(candidate, target)
                    LOGGER.info(
                        "抖音视频下载完成：%s（%.2f MB）",
                        target.name,
                        target.stat().st_size / 1048576,
                    )
                    return
                except (httpx.HTTPError, WorkflowError) as exc:
                    errors.append(f"{candidate[:80]}: {exc}")
                    LOGGER.warning(
                        "抖音 mp4 下载失败（%s，第 %s 次尝试）：%s", target.name, attempt + 1, exc
                    )
                    sleep(0.5 * (attempt + 1))
        # 失败后不留脏文件；删除失败同样只记日志（见 _best_effort_unlink 说明）。
        _best_effort_unlink(target)
        raise WorkflowError(
            "抖音视频下载失败（已重试全部直链）：" + (errors[-1] if errors else "未知错误")
        )

    def _download_candidate(self, url: str, target: Path) -> None:
        with _media_stream(
            "GET",
            url,
            timeout=180,
            headers={"User-Agent": self.MOBILE_UA, "Referer": "https://m.douyin.com/"},
            follow_redirects=True,
            trust_env=False,
        ) as response:
            response.raise_for_status()
            with target.open("wb") as output:
                for chunk in response.iter_bytes(chunk_size=1 << 16):
                    output.write(chunk)
        if target.stat().st_size < self._MIN_VIDEO_BYTES:
            raise WorkflowError(f"下载内容过小（{target.stat().st_size} 字节），疑似风控拦截页")


def is_douyin_url(url: str) -> bool:
    return media_platform(url) == "douyin"


def select_downloader(
    url: str, tmp_dir: Path, use_mock: bool
) -> MockDownloader | YtDlpDownloader | KuaishouDownloader | DouyinShareDownloader:
    if account_owner():
        try:
            canonical_media_url(url)
        except UnsafeURL as exc:
            raise WorkflowError(str(exc)) from exc
    if use_mock:
        return MockDownloader(tmp_dir)
    if is_douyin_url(url):
        # yt-dlp 的抖音通道被 a_bogus 签名墙 403（详见 DouyinShareDownloader 注释），
        # 必须优先走移动分享页方案。
        return DouyinShareDownloader(tmp_dir)
    if is_kuaishou_url(url):
        return KuaishouDownloader(tmp_dir)
    return YtDlpDownloader(tmp_dir)


_DOUYIN_ITEM_PATTERNS = (
    # /video/<id>、/note/<id>、iesdouyin.com/share/video|note/<id> 统一在此匹配。
    re.compile(r"/(?:video|note|slides)/(\d+)"),
    # 网页端「探索/发现」弹窗形式的分享链接。
    re.compile(r"[?&]modal_id=(\d+)"),
)


def normalize_url(value: str) -> str:
    value = value.strip()
    markdown_link = re.fullmatch(r"\[[^\]]+\]\((https?://[^)]+)\)", value)
    if markdown_link:
        value = markdown_link.group(1)
    if media_hostname(value) == "v.douyin.com":
        return resolve_douyin_short_url(value)
    if account_owner():
        try:
            return canonical_media_url(value, resolve_short=True)
        except (UnsafeURL, httpx.HTTPError) as exc:
            raise WorkflowError(f"视频链接无法安全解析：{exc}") from exc
    return canonicalize_douyin_url(value)


def canonicalize_douyin_url(value: str) -> str:
    """把抖音各种分享形态统一成 yt-dlp 支持的 /video/<id>。

    yt-dlp 的抖音 extractor 只匹配 /video/<id>；而分享短链常重定向到
    /note/<id>（图文笔记或改版分享页），会退化成 generic 并报
    "Unsupported URL"。这里统一改写为 /video/<id>，让 extractor 接管。
    """
    if not is_douyin_url(value):
        return value
    for pattern in _DOUYIN_ITEM_PATTERNS:
        match = pattern.search(value)
        if match:
            return f"https://www.douyin.com/video/{match.group(1)}"
    return value


def resolve_douyin_short_url(url: str) -> str:
    if media_hostname(url) != "v.douyin.com":
        return url
    try:
        if account_owner():
            return canonical_media_url(url, resolve_short=True)
        return resolve_local_douyin_short_url(url)
    except UnsafeURL as exc:
        raise WorkflowError(f"无法解析抖音短链接。{exc}") from exc
    except httpx.HTTPStatusError as exc:
        raise WorkflowError(
            f"抖音短链接返回 HTTP {exc.response.status_code}，请在抖音打开作品并重新复制链接。"
        ) from exc
    except httpx.HTTPError as exc:
        raise WorkflowError("抖音短链接暂时无法访问，请稍后重试或粘贴作品页的完整链接。") from exc


def default_cookies_file(runtime_settings: Settings = settings) -> Path:
    return runtime_settings.media_dir / "_cookies" / "cookies.txt"


def cookie_storage_path(runtime_settings: Settings = settings) -> Path:
    """Return the cookie file used by both the UI and the downloader."""
    owner = account_owner()
    if owner:
        key = hashlib.sha256(owner.encode()).hexdigest()
        return runtime_settings.db_path.parent / "account-cookies" / key / "cookies.txt"
    return runtime_settings.ytdlp_cookies_file or default_cookies_file(runtime_settings)


def shared_douyin_cookie_text(runtime_settings: Settings, *, for_download: bool = False) -> str | None:
    """Read the account's encrypted scan in memory, honoring a newer legacy import."""
    if not runtime_settings.db_path.is_file():
        return None
    owner = account_owner()
    if not owner:
        owner = f"admin:{runtime_settings.auth_username}" if runtime_settings.auth_password_hash else "local"
    try:
        saved = CredentialStore(runtime_settings.db_path).load(owner, "dy")
        if not saved:
            return None
        if saved["managed"]:
            return saved["content"]
        text = normalize_cookie_upload(saved["content"].encode("utf-8"))
    except (AttributeError, CredentialError, OSError, ValueError, sqlite3.Error):
        return None
    saved_names = summarize_cookie_text(text, include_share_domains=for_download)["present_important"]
    if not saved_names:
        return None
    path = cookie_storage_path(runtime_settings)
    try:
        legacy_names = summarize_cookie_file(path, include_share_domains=for_download)["present_important"]
        if legacy_names:
            has_ttwid = "ttwid" in saved_names
            if for_download and has_ttwid != ("ttwid" in legacy_names):
                return text if has_ttwid else None
            saved_at = saved["saved_at"]
            if saved_at is None or path.stat().st_mtime >= saved_at:
                return None
    except OSError:
        pass
    return text


def _managed_download_cookie(runtime_settings: Settings, platform: str) -> tuple[bool, str | None]:
    if not runtime_settings.db_path.is_file():
        return False, None
    from app.platform_cookies_api import credential_owner
    owner = credential_owner(runtime_settings)
    try:
        vault = CredentialStore(runtime_settings.db_path)
        current = vault.public(owner, platform)
        if current["status"] in {"revoked", "expired"}:
            return True, None
        if not current["managed"]:
            return False, None
        saved = vault.load(owner, platform)
        return True, saved["content"] if saved else None
    except (CredentialError, OSError, sqlite3.Error):
        raise WorkflowError("平台授权暂时无法读取，请到「平台 Cookies 授权」检查后重试。") from None


@contextmanager
def _task_cookie_file(url: str, task_dir: Path):
    platform = cookie_platform_for_media(url)
    text = None
    if platform:
        managed, text = _managed_download_cookie(settings, platform)
        if not managed:
            try:
                text = shared_douyin_cookie_text(settings, for_download=True) if platform == "dy" else None
                if text is None:
                    previous = resolve_cookies_file(settings)
                    text = previous.read_text(encoding="utf-8") if previous else None
                text = normalize_platform_netscape(text, platform) if text else None
            except (OSError, ValueError):
                text = None
    if not text:
        yield None
        return
    fd, filename = tempfile.mkstemp(prefix=".platform-cookies-", suffix=".txt", dir=task_dir)
    staged = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        yield staged
    finally:
        _best_effort_unlink(staged)


def resolve_cookies_file(runtime_settings: Settings = settings) -> Path | None:
    path = cookie_storage_path(runtime_settings)
    if cookie_logout_path(path).exists() and not path.exists():
        return None
    if not account_owner() and runtime_settings.ytdlp_cookies_file:
        if not runtime_settings.ytdlp_cookies_file.exists():
            raise ExternalDependencyError(f"YTDLP_COOKIES_FILE 指向的文件不存在：{runtime_settings.ytdlp_cookies_file}")
        return runtime_settings.ytdlp_cookies_file

    project_cookies = cookie_storage_path(runtime_settings)
    if is_usable_cookies_file(project_cookies):
        return project_cookies
    return None


def browser_cookie_fallback_allowed(runtime_settings: Settings | None = None) -> bool:
    config = runtime_settings or settings
    return not account_owner() and not cookie_logout_path(cookie_storage_path(config)).exists()


def is_usable_cookies_file(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return any(
        line.strip() and (not line.startswith("#") or line.startswith("#HttpOnly_")) and "\t" in line
        for line in lines
    )


def _best_effort_unlink(path: Path) -> None:
    """删除文件，失败只记日志不抛出。

    用 BaseException 是刻意的：清理属于收尾动作，某些运行环境（沙箱/内嵌
    解释器）会把 unlink 拦截成 SystemExit，它不属于 Exception，若用
    except Exception 仍会击穿调用方，让已经成功的下载/转写前功尽弃。
    """
    try:
        path.unlink(missing_ok=True)
    except BaseException as exc:  # noqa: BLE001 - 清理路径，吞掉一切错误
        LOGGER.warning("文件删除失败，已忽略：%s（%s）", path, exc)


def _usable_temp_dir(value: str | None) -> bool:
    """判断环境变量给出的临时目录是否真实存在且可写。

    Windows 的 yt-dlp.exe 是 PyInstaller 单文件打包，bootloader 启动时必须在
    TMP/TEMP 目录下创建 _MEI<pid>xxxx 解压目录；创建失败 5 次会直接退出并打印
    "[PYI-<pid>:ERROR] Could not create temporary directory!"。
    仅检查 is_dir() 不够：TEMP 可能指向一个「同名文件」，此时 GetTempPathW
    的存在性检查会放行，而 CreateDirectory 必败——这正是该错误的复现条件。
    """
    if not value:
        return False
    try:
        path = Path(value)
        if not path.is_dir():
            return False
        probe = path / f".vi-temp-probe-{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _sanitize_temp_environment(environment: dict[str, str]) -> None:
    """派生子进程前把临时目录环境变量规范化为真实可写目录。

    服务进程的环境继承自启动它的终端/托管程序，里面的 TMP/TEMP 可能是无效
    路径（指向文件、已被清理、不可写），会直接打断 yt-dlp.exe 的启动。
    这里逐项校验，不可用就替换成应用自己的任务临时目录（启动时已确保存在）。
    """
    fallback = str(settings.tmp_dir.resolve())
    checked: dict[str, bool] = {}
    for name in ("TMP", "TEMP", "TMPDIR"):
        value = environment.get(name)
        if value not in checked:
            checked[value] = _usable_temp_dir(value)
        if checked[value]:
            continue
        if value:
            LOGGER.warning("子进程临时目录 %s=%s 不可用，改用 %s", name, value, fallback)
        environment[name] = fallback


def _run_yt_dlp(cmd: list[str], *, task_id: str | None = None) -> subprocess.CompletedProcess[str]:
    """运行 yt-dlp，忽略失效的系统代理，并在任务暂停/删除时及时中止子进程树。"""
    environment = os.environ.copy()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        environment.pop(name, None)
    environment["NO_PROXY"] = "*"
    environment["no_proxy"] = "*"
    _sanitize_temp_environment(environment)
    if task_id:
        execution_registry.raise_if_stopped(task_id)
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if task_id:
        execution_registry.register_process(task_id, process)
    try:
        stdout, stderr = process.communicate(timeout=DOWNLOAD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        terminate_process_tree(process)
        try:
            process.communicate(timeout=5)
        except Exception:
            pass
        raise WorkflowError(
            f"下载超过 {DOWNLOAD_TIMEOUT_SECONDS // 60} 分钟仍未完成，已中止。"
            "请确认网络可达，或改用「上传文件分析」绕开平台下载。"
        ) from exc
    finally:
        if task_id:
            execution_registry.unregister_process(task_id, process)
    if task_id:
        execution_registry.raise_if_stopped(task_id)
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def _cookie_args(cookies_file: Path | None, task_dir: Path) -> list[str]:
    """构造 yt-dlp 的 cookies 参数。

    关键：把 cookies 复制成任务目录下的临时副本再交给 yt-dlp。yt-dlp 退出时会
    回写 cookies 文件，若直接指向共享文件，并发任务/文件被占用/只读时会抛
    PermissionError，并连带让整个下载失败。
    """
    if cookies_file is not None:
        staged = task_dir / ".yt-dlp-cookies.txt"
        try:
            shutil.copyfile(cookies_file, staged)
            return ["--cookies", str(staged)]
        except OSError:
            LOGGER.warning("暂存 cookies 失败，回退使用原始文件：%s", cookies_file)
            return ["--cookies", str(cookies_file)]
    if browser_cookie_fallback_allowed() and settings.ytdlp_cookies_from_browser:
        return ["--cookies-from-browser", settings.ytdlp_cookies_from_browser]
    return []


def _run_yt_dlp_with_cookie_recovery(
    cmd: list[str] | Callable[[], list[str]], *, refresh_browser: bool = True, task_id: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """执行 yt-dlp；失败时重试，遇到 cookies 失效先刷新再重试。

    cmd 既可以是完整命令列表，也可以是「返回命令列表」的可调用对象——
    后者用于每次重试前重新暂存 cookies，使浏览器刷新的 cookies 能生效。
    """
    build = cmd if callable(cmd) else (lambda: cmd)
    completed = _run_yt_dlp(build(), task_id=task_id) if task_id else _run_yt_dlp(build())
    for attempt in range(DOWNLOAD_RETRY_COUNT):
        if completed.returncode == 0:
            break
        if task_id:
            execution_registry.raise_if_stopped(task_id)

        # yt-dlp 的 Fresh cookies/403 可能只是抖音临时风控；即使当前
        # 没有可用浏览器，也要继续重试，而不是第一次失败就直接结束任务。
        if refresh_browser and _needs_fresh_cookies(completed):
            _refresh_project_cookies_from_browser()

        LOGGER.warning(
            "yt-dlp attempt %s/%s failed; retrying in %.1fs.",
            attempt + 1,
            DOWNLOAD_RETRY_COUNT + 1,
            0.5 * (attempt + 1),
        )
        sleep(0.5 * (attempt + 1))
        if task_id:
            execution_registry.raise_if_stopped(task_id)
        completed = _run_yt_dlp(build(), task_id=task_id) if task_id else _run_yt_dlp(build())
    return completed


def _needs_fresh_cookies(completed: subprocess.CompletedProcess[str]) -> bool:
    if completed.returncode == 0:
        return False
    detail = f"{completed.stderr}\n{completed.stdout}".lower()
    return "fresh cookies" in detail or "cookies are needed" in detail


def _refresh_project_cookies_from_browser() -> bool:
    if not browser_cookie_fallback_allowed() or settings.ytdlp_cookies_file is not None:
        return False
    try:
        from app.browser_cookies import capture_douyin_cookies, cookie_browser_status

        status = cookie_browser_status()
        if not status.get("running") or not status.get("has_douyin_tab"):
            return False
        captured = capture_douyin_cookies(settings)
        if captured.get("saved"):
            LOGGER.info("Refreshed Douyin cookies from the dedicated browser; retrying yt-dlp once.")
            return True
    except Exception as exc:
        LOGGER.warning("Could not refresh Douyin cookies from the dedicated browser: %s", exc)
    return False


def friendly_download_error(detail: str, *, cookies_configured: bool = False, include_detail: bool = True) -> str:
    lower = detail.lower()
    if "could not copy chrome cookie database" in lower or "failed to decrypt with dpapi" in lower:
        return (
            "无法读取本机浏览器 cookies。请在浏览器中导出 Netscape 格式 cookies.txt，"
            "然后在「平台 Cookies 授权」粘贴并验证。"
        )
    if "could not create temporary directory" in lower:
        return (
            "本机临时目录不可用，yt-dlp 无法启动。请检查系统 TMP/TEMP 环境变量是否指向"
            "有效且可写的目录（或重启本服务后重试）。"
        )
    if "unable to connect to proxy" in lower or "proxyerror" in lower:
        return "本机代理服务不可用，无法连接到配置的代理地址。请启动代理服务或清除 HTTP_PROXY/HTTPS_PROXY 后重试。"
    if "unsupported url" in lower:
        return (
            "yt-dlp 无法识别该链接。抖音图文/笔记（/note/）或改版分享页通常无法直接下载，"
            "请在 App 内下载后改用“上传文件分析”，或换用该作品的视频链接。"
        )
    if "http error 567" in lower:
        return (
            "B 站下载节点拒绝了请求（HTTP 567）。请稍后重试，"
            "或在「平台 Cookies 授权」更新 B 站 Cookie。仍失败可改用「上传文件分析」。"
        )
    if "no video formats found" in lower or "requested format is not available" in lower:
        return "该链接没有可用的视频流（可能是图文帖、直播回放或已下架），请改用上传文件分析。"
    if "fresh cookies" in lower or "cookies are needed" in lower:
        if cookies_configured:
            return (
                "平台拒绝了当前登录态。请在「平台 Cookies 授权」更新 Cookie。"
                "若仍失败，可能是临时风控，请稍后重试或改用上传本地视频。"
            )
        return (
            "该平台需要登录态 Cookies。请在「平台 Cookies 授权」粘贴对应平台的导出文本后重试。"
        )
    return detail if include_detail else "平台暂时未返回可下载内容，请稍后重试。"
