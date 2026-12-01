from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import sys

from fastapi.testclient import TestClient
import pytest

from app.adapters.downloader import DownloadedMedia
from app.config import Settings
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo
from app.task_store import SQLiteTaskStore
import app.main as main
import app.workflow as workflow


def test_image_post_uses_all_images_and_never_transcribes_background_song(tmp_path, monkeypatch):
    from app.adapters import image_ocr
    images = [tmp_path / '0001.png', tmp_path / '0002.png']
    for image in images:
        image.touch()
    source = tmp_path / 'song.mp3'
    source.touch()
    media = DownloadedMedia(source, '图文作品', '作者', 71, 'https://www.douyin.com/note/123',
        source_kind='image_post_audio', image_count=2,
        image_sources=(('https://cdn.example.com/one',), ('https://cdn.example.com/two',)))
    monkeypatch.setattr(workflow, 'select_downloader', lambda *a: SimpleNamespace(download_audio=lambda *a: media))
    monkeypatch.setattr(workflow, 'select_transcriber', lambda *a: pytest.fail('image post was sent to speech ASR'))
    monkeypatch.setattr(image_ocr, 'download_post_images', lambda *a: images)
    monkeypatch.setattr(image_ocr, '_run_local_worker', lambda *a, **k:
        SimpleNamespace(returncode=0, stdout=json.dumps({'texts': ['第一张可辨正文', '第二张可辨正文']}).encode()))
    class Analyzer:
        def analyze(self, transcript, mode, *, metadata, **kwargs):
            assert '第一张可辨正文' in transcript and '第二张可辨正文' in transcript
            assert '图片' in metadata['content_scope']
            return '## 一句话核心\n根据两张图片正文生成的总结。'
    monkeypatch.setattr(workflow, '_select_llm', lambda *a: Analyzer())
    cfg = replace(Settings(), mock_mode=False, auth_password_hash=None, tmp_dir=tmp_path / 'tmp',
                  results_dir=tmp_path / 'results', db_path=tmp_path / 'tasks.db', image_ocr_python=sys.executable)
    result = workflow.analyze(AnalyzeRequest(url=media.source_url, with_comments=False), 'image-post', cfg)
    assert '\n\n[图片 1]\n第一张可辨正文\n\n[图片 2]\n第二张可辨正文' in result.transcript
    assert '图文作品，共 2 张图片' == main._chat_metadata(result)['duration']
    assert '图片' in main._chat_metadata(result)['content_scope']
    assert result.segments == []
    assert result.media.source_kind == 'image_post'
    assert result.media.image_paths == [str(p) for p in images]
    assert result.diagnostics['asr_provider'] == 'image_ocr'
    assert result.diagnostics['audio_used_for_transcript'] is False
    assert result.diagnostics['transcribe_seconds'] == 0
    assert result.diagnostics['ocr_seconds'] >= 0
    assert json.loads(Path(result.artifacts['result_json']).read_text(encoding='utf-8'))['media']['image_count'] == 2


def test_image_source_scope_is_included_in_summary_prompt():
    from app.prompts import build_prompt
    prompt = build_prompt(AnalysisMode.summary, '[图片 1]\n正文', metadata={'content_scope': '仅识别图片正文，配乐没有作为文字依据。'})
    assert '仅识别图片正文，配乐没有作为文字依据。' in prompt


def test_image_endpoint_checks_owner_index_and_local_path(tmp_path, monkeypatch):
    store = SQLiteTaskStore(tmp_path / 'tasks.db')
    monkeypatch.setattr(main, 'task_store', store)
    cfg = replace(main.settings, tmp_dir=tmp_path / 'tmp')
    monkeypatch.setattr(main, 'settings', cfg)
    task = store.create(AnalyzeRequest(url='https://www.douyin.com/note/123', client_id='owner'))
    image_dir = cfg.tmp_dir / task.task_id / 'images'
    image_dir.mkdir(parents=True)
    image = image_dir / '0001.png'
    from PIL import Image
    Image.new('RGB', (3, 3), 'white').save(image)
    result = AnalysisResult(mode=AnalysisMode.summary, transcript='图片正文', output='总结',
        media=MediaInfo(source_url=task.request.url, source_kind='image_post', image_count=1, image_paths=[str(image)]))
    store.set_succeeded(task.task_id, result)
    client = TestClient(main.app)
    url = f'/tasks/{task.task_id}/images/1'
    assert client.get(url, headers={'X-Client-Id': 'other'}).status_code == 404
    response = client.get(url, headers={'X-Client-Id': 'owner'})
    assert response.status_code == 200 and response.headers['content-type'].startswith('image/png')
    assert client.get(f'/tasks/{task.task_id}/images/2', headers={'X-Client-Id': 'owner'}).status_code == 404
    video = client.get(f'/tasks/{task.task_id}/video', headers={'X-Client-Id': 'owner'})
    assert video.status_code == 422 and '图文' in video.json()['detail']
    result.media.image_paths = [str(tmp_path / 'outside.png')]
    (tmp_path / 'outside.png').write_bytes(image.read_bytes())
    store.set_succeeded(task.task_id, result)
    assert client.get(url, headers={'X-Client-Id': 'owner'}).status_code == 404
