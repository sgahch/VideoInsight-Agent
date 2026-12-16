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


def test_image_post_uses_all_images_and_skips_zero_byte_audio(tmp_path, monkeypatch):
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
    assert result.diagnostics['audio_asr_status'] == 'none'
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


@pytest.fixture
def dual_channel(tmp_path, monkeypatch):
    from app.adapters import image_ocr
    from app.schemas import TranscriptSegment
    images = [tmp_path / 'one.png', tmp_path / 'two.png']
    for image in images:
        image.touch()
    audio = tmp_path / 'speech.mp3'
    audio.write_bytes(b'audio fixture')
    media = DownloadedMedia(audio, '作品说明', '作者', 71, 'https://www.douyin.com/note/123',
                            image_sources=(('https://cdn.example.com/one',), ('https://cdn.example.com/two',)))
    cfg = replace(Settings(), mock_mode=False, auth_password_hash=None, asr_require_timestamps=True,
                  tmp_dir=tmp_path / 'tmp', media_dir=tmp_path / 'media',
                  results_dir=tmp_path / 'results', db_path=tmp_path / 'tasks.db')
    monkeypatch.setattr(workflow, 'select_downloader', lambda *a: SimpleNamespace(download_audio=lambda *a: media))
    monkeypatch.setattr(image_ocr, 'download_post_images', lambda *a: images)
    monkeypatch.setattr(image_ocr, '_run_local_worker', lambda *a, **k:
        SimpleNamespace(returncode=0, stdout=json.dumps({'texts': ['第一张正文', '第二张正文']}).encode()))
    metadata_seen = []
    class Analyzer:
        def analyze(self, transcript, mode, *, metadata, **kwargs):
            metadata_seen.append(metadata)
            return '## 核心\n测试总结'
    monkeypatch.setattr(workflow, '_select_llm', lambda *a: Analyzer())
    transcriber = SimpleNamespace(last_duration=12.345, diagnostics={'asr_provider': 'actual', 'asr_model': 'fallback-model'},
        transcribe=lambda *a, **k: [TranscriptSegment(start=0, end=1, text=' Hello '),
                                   TranscriptSegment(start=1, end=2, text='world')])
    def select(config, mock):
        assert config.asr_require_timestamps is False
        assert mock is False
        return transcriber
    monkeypatch.setattr(workflow, 'select_transcriber', select)
    return cfg, media, transcriber, metadata_seen


def run_image(env, **kwargs):
    cfg, media, _, _ = env
    return workflow.analyze(AnalyzeRequest(url=media.source_url, with_comments=False), 'dual-image', cfg, **kwargs)


def test_image_audio_is_appended_with_boundaries_and_separate_study_block(dual_channel):
    from app.study import study_document
    result = run_image(dual_channel)
    assert result.transcript.endswith('\n\n[配乐/语音逐字稿]\nHello\nworld')
    assert '第一张正文' in result.transcript and '第二张正文' in result.transcript
    assert result.segments == [] and result.diagnostics['asr_timestamps'] is False
    assert result.media.source_kind == 'image_post'
    assert result.diagnostics['audio_used_for_transcript'] is True
    assert result.diagnostics['audio_asr_status'] == 'ok'
    assert result.diagnostics['audio_asr_provider'] == 'actual'
    assert result.diagnostics['audio_asr_model'] == 'fallback-model'
    assert result.diagnostics['media_duration_seconds'] == 12.35
    assert result.diagnostics['transcribe_seconds'] >= 0
    for metadata in [dual_channel[3][-1], main._chat_metadata(result)]:
        assert '已提取配乐/语音逐字稿' in metadata['content_scope']
    blocks = study_document(result).blocks
    assert [b.text for b in blocks][-2:] == ['[图片 2]\n第二张正文', '[配乐/语音逐字稿]\nHello\nworld']
    assert all(b.start is None and b.end is None for b in blocks)


@pytest.mark.parametrize('missing', ['none', 'missing', 'directory'])
def test_image_without_audio_file_does_not_select_asr(dual_channel, monkeypatch, missing):
    cfg, media, transcriber, seen = dual_channel
    path = {'none': None, 'missing': cfg.tmp_dir / 'absent.mp3', 'directory': media.audio_path.parent}[missing]
    media = replace(media, audio_path=path)
    monkeypatch.setattr(workflow, 'select_downloader', lambda *a: SimpleNamespace(download_audio=lambda *a: media))
    monkeypatch.setattr(workflow, 'select_transcriber', lambda *a: pytest.fail('no audio file'))
    result = run_image((cfg, media, transcriber, seen))
    assert result.diagnostics['audio_asr_status'] == 'none'
    assert result.diagnostics['audio_used_for_transcript'] is False
    assert result.diagnostics['transcribe_seconds'] == 0


def test_image_audio_provider_and_duration_fallbacks(dual_channel):
    cfg, _, transcriber, _ = dual_channel
    transcriber.diagnostics = None
    transcriber.last_duration = None
    result = run_image(dual_channel)
    assert result.diagnostics['audio_asr_provider'] == cfg.asr_provider
    assert result.diagnostics['audio_asr_model'] == cfg.asr_model
    assert result.diagnostics['media_duration_seconds'] == 71


def test_pause_interrupts_stalled_audio_without_waiting_for_timeout(dual_channel):
    from app.task_control import TaskInterrupted, execution_registry
    from threading import Event
    from time import perf_counter
    release, finished = Event(), Event()
    handle = execution_registry.begin('dual-image', 0)
    def stalled(*args, **kwargs):
        handle.stop('paused')
        release.wait(3)
        finished.set()
        return []
    dual_channel[2].transcribe = stalled
    started = perf_counter()
    try:
        with pytest.raises(TaskInterrupted):
            run_image(dual_channel)
        assert perf_counter() - started < 2
    finally:
        release.set()
        assert finished.wait(2)
        execution_registry.end(handle)


@pytest.mark.parametrize('peer,expected', [('127.0.0.1', True), ('192.0.2.1', False)])
def test_analysis_interactive_grant_is_ephemeral_and_recovery_cannot_replay_it(dual_channel, monkeypatch, peer, expected):
    from app import comments_api
    from local_helper import core
    cfg, media, _, _ = dual_channel
    cfg = replace(cfg, comment_crawler_url='http://127.0.0.1:8090', comment_crawler_token='test-token')
    store = SQLiteTaskStore(cfg.db_path)
    monkeypatch.setattr(main, 'settings', cfg)
    monkeypatch.setattr(workflow, 'settings', cfg)
    monkeypatch.setattr(main, 'task_store', store)
    monkeypatch.setattr(comments_api, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(core, 'browser_launch_issue', lambda: None)
    monkeypatch.setattr(comments_api, 'prepare_account_cookies', lambda *a: None)
    calls, queued = [], []
    monkeypatch.setattr(comments_api, 'service_request', lambda *a, **k: calls.append(k['json']) or {'id': 'comments'})
    monkeypatch.setattr(main, 'task_queue', SimpleNamespace(submit=lambda task_id, store, target, *args:
                                                          queued.append((target, args))))
    client = TestClient(main.app, base_url='http://localhost:8000', client=(peer, 12345))
    payload = {'url': media.source_url, 'client_id': 'owner', 'interactive': True, 'local_interactive': True}
    denied = client.post('/analyze', json=payload, headers={'Origin': 'https://evil.test'})
    assert denied.status_code == 403 and queued == []
    response = client.post('/analyze', json=payload)
    assert response.status_code == 202, response.text
    task_id = response.json()['task_id']
    with store._connect() as conn:
        request_json = conn.execute('SELECT request_json FROM tasks WHERE task_id=?', (task_id,)).fetchone()[0]
    assert 'interactive' not in request_json
    target, args = queued.pop()
    target(*args)
    assert store.get(task_id).status.value == 'succeeded'
    assert calls[-1].get('interactive', False) is expected
    recovered = store.create(AnalyzeRequest.model_validate_json(request_json))
    main._resume_task(SimpleNamespace(task_id=recovered.task_id, request=recovered.request, media_path=None))
    target, args = queued.pop()
    target(*args)
    assert store.get(recovered.task_id).status.value == 'succeeded'
    assert calls[-1].get('interactive', False) is False


@pytest.mark.parametrize('texts', [[], [' ', '\n']])
def test_empty_audio_keeps_ocr(dual_channel, texts):
    from app.schemas import TranscriptSegment
    dual_channel[2].transcribe = lambda *a, **k: [TranscriptSegment(start=0, end=0, text=t) for t in texts]
    result = run_image(dual_channel)
    assert result.diagnostics['audio_asr_status'] == 'empty'
    assert result.diagnostics['audio_used_for_transcript'] is False
    assert '[配乐/语音逐字稿]' not in result.transcript
    assert '第二张正文' in result.transcript


@pytest.mark.parametrize('stage', ['select', 'transcribe'])
def test_audio_provider_failure_preserves_ocr_without_secrets(dual_channel, monkeypatch, stage):
    from app.adapters.multi_asr import ProviderError
    def fail(*args, **kwargs):
        raise ProviderError('auth', 'synthetic-secret')
    if stage == 'select':
        monkeypatch.setattr(workflow, 'select_transcriber', fail)
    else:
        dual_channel[2].transcribe = fail
    result = run_image(dual_channel)
    assert result.diagnostics['audio_asr_status'] == 'failed'
    assert result.diagnostics['audio_asr_error_category'] == 'auth'
    assert result.diagnostics['audio_used_for_transcript'] is False
    assert '第二张正文' in result.transcript
    assert 'synthetic-secret' not in result.model_dump_json()


def test_audio_interruption_propagates_and_keeps_ocr_checkpoint(dual_channel):
    from app.task_control import TaskInterrupted
    updates = []
    def interrupt(*args, **kwargs):
        assert kwargs['reporter'] is None
        raise TaskInterrupted('paused')
    dual_channel[2].transcribe = interrupt
    with pytest.raises(TaskInterrupted):
        run_image(dual_channel, on_update=lambda result: updates.append(result.model_copy(deep=True)))
    assert '第二张正文' in updates[-1].transcript
    assert updates[-1].diagnostics['transcript_complete'] is False


def test_audio_timeout_is_bounded_and_late_result_cannot_change_ocr(dual_channel):
    from threading import Event
    from time import perf_counter
    release, finished = Event(), Event()
    cfg, media, transcriber, seen = dual_channel
    def stalled(*args, **kwargs):
        release.wait(3)
        finished.set()
        return []
    transcriber.transcribe = stalled
    start = perf_counter()
    try:
        result = run_image((replace(cfg, image_ocr_timeout_seconds=.05), media, transcriber, seen))
        assert perf_counter() - start < 2
        assert result.diagnostics['audio_asr_status'] == 'failed'
        assert result.diagnostics['audio_asr_error_category'] == 'TimeoutError'
        assert '第二张正文' in result.transcript
    finally:
        release.set()
        assert finished.wait(2)


@pytest.mark.parametrize('status', ['ok', 'empty', 'none', None])
def test_image_reuse_preserves_provenance_and_upgrades_legacy(dual_channel, status):
    from app.source_reuse import resolve_reuse
    cfg, media, _, seen = dual_channel
    store = SQLiteTaskStore(cfg.db_path)
    source = store.create(AnalyzeRequest(url=media.source_url, client_id='owner'))
    result = AnalysisResult(mode=AnalysisMode.summary, transcript='[图片 1]\n正文', output='总结',
        media=MediaInfo(source_url=media.source_url, source_kind='image_post', image_count=1),
        diagnostics={'audio_used_for_transcript': status == 'ok', 'asr_timestamps': False,
                     'audio_asr_provider': 'actual', 'audio_asr_model': 'fallback-model'})
    if status:
        result.diagnostics['audio_asr_status'] = status
    if status == 'ok':
        result.transcript += '\n\n[配乐/语音逐字稿]\nHello\nworld'
    store.set_succeeded(source.task_id, result)
    saved = store.get(source.task_id)
    reused, _ = resolve_reuse([saved], current_task=None, target_task_id='next', runtime_settings=cfg,
                             require_timestamps=False, allow_mock=False)
    if status is None:
        assert reused is None
        return
    assert reused.audio_used_for_transcript is (status == 'ok')
    assert reused.audio_asr_provider == 'actual' and reused.audio_asr_model == 'fallback-model'
    next_result = workflow.analyze(AnalyzeRequest(url=media.source_url, with_comments=False), 'next', cfg,
                                  store=store, owner_id='owner')
    assert next_result.diagnostics['reused_transcript_from'] == source.task_id
    assert next_result.transcript == result.transcript
    assert next_result.diagnostics['audio_asr_status'] == status
    assert next_result.diagnostics['audio_asr_provider'] == 'actual'
    assert ('已提取配乐/语音逐字稿' in seen[-1]['content_scope']) is (status == 'ok')


def test_regeneration_retains_audio_provenance_and_prompt_scope(dual_channel):
    from app.regeneration import RegenerationStore, RegenerateRequest, run_regeneration_task
    cfg, media, _, seen = dual_channel
    result = run_image(dual_channel)
    store = SQLiteTaskStore(cfg.db_path)
    source = store.create(AnalyzeRequest(url=media.source_url, client_id='owner'))
    store.set_succeeded(source.task_id, result)
    snapshots = RegenerationStore(cfg)
    new_id, request = snapshots.create(source.task_id, 'owner', RegenerateRequest(mode='summary', idempotency_key='one'))
    run_regeneration_task(new_id, request, store, cfg)
    saved = store.get(new_id)
    assert saved.status.value == 'succeeded'
    for key in ['audio_used_for_transcript', 'audio_asr_provider', 'audio_asr_model', 'audio_asr_status', 'ocr_seconds']:
        assert saved.result.diagnostics[key] == result.diagnostics[key]
    assert '已提取配乐/语音逐字稿' in seen[-1]['content_scope']
