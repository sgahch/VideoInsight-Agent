from dataclasses import replace
import io
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import httpx
from PIL import Image
import pytest

from app.config import Settings
from app.errors import WorkflowError


def png():
    data = io.BytesIO()
    Image.new('RGB', (3, 3), 'white').save(data, format='PNG')
    return data.getvalue()


def test_image_download_keeps_all_pages_in_original_order(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    content = png()
    def request(req):
        assert req.url.host == 'cdn.example.com'
        return httpx.Response(200, content=content)
    monkeypatch.setattr(module, '_image_client', lambda: httpx.Client(transport=httpx.MockTransport(request)))
    images = module.download_post_images(
        [('https://cdn.example.com/first',), ('https://cdn.example.com/second',)], tmp_path)
    assert [p.name for p in images] == ['0001.png', '0002.png']
    assert all(Image.open(p).size == (3, 3) for p in images)


def test_failed_image_cannot_silently_shorten_the_post(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    def request(req):
        return httpx.Response(404) if req.url.path.endswith('second') else httpx.Response(200, content=png())
    monkeypatch.setattr(module, '_image_client', lambda: httpx.Client(transport=httpx.MockTransport(request)))
    with pytest.raises(WorkflowError, match='第 2 张'):
        module.download_post_images(
            [('https://cdn.example.com/first',), ('https://cdn.example.com/second',)], tmp_path)


def test_oversized_image_is_rejected_before_decode(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    monkeypatch.setattr(module, 'MAX_IMAGE_BYTES', 8)
    monkeypatch.setattr(module, '_image_client', lambda: httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b'x' * 9))))
    with pytest.raises(WorkflowError, match='大小上限'):
        module.download_post_images([('https://cdn.example.com/large',)], tmp_path)


def test_image_download_rejects_redirects_outside_platform_cdns(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    http_client = httpx.Client

    def request(req):
        assert req.url.host == 'p26-sign.douyinpic.com'
        return httpx.Response(302, headers={'Location': 'https://example.com/image.png'})

    def make_client(**options):
        return http_client(**(options | {'transport': httpx.MockTransport(request)}))

    monkeypatch.setattr(module.httpx, 'Client', make_client)
    with pytest.raises(WorkflowError, match='无法安全读取'):
        module.download_post_images([('https://p26-sign.douyinpic.com/image.webp',)], tmp_path)


def test_ocr_keeps_empty_image_position_and_never_creates_timestamps(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    images = [tmp_path / '0001.png', tmp_path / '0002.png']
    for image in images:
        image.write_bytes(png())
    def run(args, *, env, timeout):
        request = json.loads(Path(args[-1]).read_text(encoding='utf-8'))
        assert request['images'] == [str(p) for p in images]
        return SimpleNamespace(returncode=0, stdout=json.dumps({'texts': ['第一张图片的正文', '']}).encode())
    monkeypatch.setattr(module, '_run_local_worker', run)
    engine = module.ImagePostTranscriber(replace(Settings(), tmp_dir=tmp_path,
        image_ocr_python=sys.executable), images, caption='作者提供的作品说明')
    segments = engine.transcribe(None, 'image-job')
    text = '\n'.join(s.text for s in segments)
    assert '[图片 1]' in text and '第一张图片的正文' in text
    assert '[图片 2]' in text and '未识别到可辨文字' in text
    assert '作者提供的作品说明' in text
    assert engine.timestamps is False and engine.last_duration is None
    assert engine.diagnostics['empty_images'] == [2]
    assert engine.diagnostics['asr_provider'] == 'image_ocr'


def test_missing_ocr_page_is_a_failure_not_a_complete_transcript(tmp_path, monkeypatch):
    from app.adapters import image_ocr as module
    images = [tmp_path / '0001.png', tmp_path / '0002.png']
    for image in images:
        image.write_bytes(png())
    monkeypatch.setattr(module, '_run_local_worker', lambda *a, **k:
                        SimpleNamespace(returncode=0, stdout=b'{"texts":["one page only"]}'))
    engine = module.ImagePostTranscriber(replace(Settings(), tmp_dir=tmp_path,
        image_ocr_python=sys.executable), images)
    with pytest.raises(WorkflowError, match='不完整'):
        engine.transcribe(None, 'image-job')


def test_ocr_worker_preserves_reading_order_and_filters_unreadable_lines():
    from app.adapters.image_ocr_worker import recognized_text
    lines = [([], '第一行', .99), ([], '不可靠文字', .1), ([], '第二行', .9)]
    assert recognized_text(lines) == '第一行\n第二行'
    assert recognized_text(None) == ''
