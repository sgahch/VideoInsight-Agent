"""Ordered image-post downloads and isolated, local OCR inference."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from app.account_auth import account_owner
from app.adapters.multi_asr import _run_local_worker
from app.errors import WorkflowError
from app.schemas import TranscriptSegment
from app.url_safety import PublicOnlyTransport, UnsafeURL

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_POST_IMAGES = 100
DOUYIN_IMAGE_DOMAINS = ('douyinpic.com', 'douyinstatic.com', 'byteimg.com')


def _check_image_request(request: httpx.Request) -> None:
    url = request.url
    official = any(url.host == domain or url.host.endswith('.' + domain)
                   for domain in DOUYIN_IMAGE_DOMAINS)
    if not official or url.scheme != 'https' or url.port not in (None, 443) or url.userinfo or url.fragment:
        raise UnsafeURL('Expected an HTTPS Douyin image CDN URL')


def _image_client():
    # Match the existing downloader's account/public versus local-admin policy.
    return httpx.Client(transport=PublicOnlyTransport() if account_owner() else None, trust_env=False,
                        follow_redirects=True, max_redirects=5, timeout=30,
                        event_hooks={'request': [_check_image_request]})


def download_post_images(sources, target_dir: Path) -> list[Path]:
    if not sources or len(sources) > MAX_POST_IMAGES:
        raise WorkflowError('图文图片数量无效或超过处理上限。')
    target_dir.mkdir(parents=True, exist_ok=True)
    output = []
    with _image_client() as client:
        for number, candidates in enumerate(sources, 1):
            target = target_dir / f'{number:04d}.png'
            last_error = '未提供图片地址'
            for url in candidates:
                try:
                    with client.stream('GET', url) as response:
                        if response.status_code in (401, 403, 429):
                            raise WorkflowError(f'第 {number} 张图片访问被拒绝（HTTP {response.status_code}），请检查原作品权限或稍后重试。')
                        response.raise_for_status()
                        content = bytearray()
                        for chunk in response.iter_bytes(65536):
                            content.extend(chunk)
                            if len(content) > MAX_IMAGE_BYTES:
                                raise WorkflowError(f'第 {number} 张图片超过大小上限。')
                    with Image.open(io.BytesIO(content)) as image:
                        if image.width * image.height > MAX_IMAGE_PIXELS:
                            raise WorkflowError(f'第 {number} 张图片超过像素上限。')
                        ImageOps.exif_transpose(image).convert('RGB').save(target, format='PNG')
                    output.append(target)
                    break
                except (UnsafeURL, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                    raise WorkflowError(f'第 {number} 张图片无法安全读取。') from exc
                except (httpx.HTTPError, OSError, UnidentifiedImageError) as exc:
                    last_error = type(exc).__name__
            else:
                raise WorkflowError(f'第 {number} 张图片下载失败（{last_error}），未返回不完整的图文正文。')
    return output


class ImagePostTranscriber:
    timestamps = False
    last_duration = None

    def __init__(self, settings, images: list[Path], *, caption: str = ''):
        self.settings = settings
        self.images = images
        self.caption = caption
        self.diagnostics = {}

    def transcribe(self, audio_path, task_id, reporter=None):
        python = self.settings.image_ocr_python or sys.executable
        if not Path(python).is_file():
            raise WorkflowError('图片文字识别环境未配置，请先安装 requirements-ocr.txt 并设置 IMAGE_OCR_PYTHON。')
        if not self.images:
            raise WorkflowError('图文作品没有可识别的图片。')
        work_dir = self.settings.tmp_dir / task_id
        work_dir.mkdir(parents=True, exist_ok=True)
        deadline = monotonic() + self.settings.image_ocr_timeout_seconds
        if reporter:
            if hasattr(reporter, 'mark_image_ocr_started'):
                reporter.mark_image_ocr_started(len(self.images))
            else:
                reporter.mark_transcribe_started(None, len(self.images))
        texts = []
        for start in range(0, len(self.images), 10):
            batch = self.images[start:start + 10]
            request_file = work_dir / f'ocr-request-{start:04d}.json'
            try:
                request_file.write_text(json.dumps({'images': [str(p) for p in batch]}), encoding='utf-8')
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise WorkflowError('图片文字识别总时限已到，未返回不完整正文。')
                result = _run_local_worker([python, '-m', 'app.adapters.image_ocr_worker', str(request_file)],
                    env=dict(os.environ, HF_HUB_OFFLINE='1'), timeout=remaining, task_id=task_id)
                if result.returncode:
                    raise WorkflowError('图片文字识别进程失败，请检查 OCR 环境及已安装模型。')
                try:
                    values = json.loads(result.stdout)['texts']
                    if not isinstance(values, list) or len(values) != len(batch) or not all(isinstance(v, str) for v in values):
                        raise ValueError()
                except (ValueError, KeyError, TypeError):
                    raise WorkflowError('图片文字识别结果不完整，未返回缺页正文。') from None
                texts.extend(values)
                if reporter:
                    reporter.on_transcribe_chunk(len(texts), len(self.images))
            except subprocess.TimeoutExpired:
                raise WorkflowError('图片文字识别超时，处理进程已终止。') from None
            finally:
                request_file.unlink(missing_ok=True)
        self.diagnostics = {'asr_provider': 'image_ocr', 'asr_model': 'RapidOCR-1.4.4',
            'transcript_source': 'image_ocr', 'image_count': len(texts),
            'empty_images': [i for i, text in enumerate(texts, 1) if not text.strip()],
            'audio_used_for_transcript': False}
        segments = []
        if self.caption.strip():
            segments.append(TranscriptSegment(text='[作品说明]\n' + self.caption.strip()))
        segments.extend(TranscriptSegment(text=f'[图片 {i}]\n{text.strip() or "未识别到可辨文字"}')
                        for i, text in enumerate(texts, 1))
        return segments
