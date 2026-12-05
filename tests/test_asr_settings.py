from dataclasses import replace
from pathlib import Path
import json

import pytest
from fastapi.testclient import TestClient
import app.main as main
from app.config import Settings

@pytest.fixture
def api(tmp_path,monkeypatch):
    cfg=replace(Settings(),db_path=tmp_path/'tasks.db',auth_password_hash=None,
                siliconflow_api_key=None,cloudflare_api_token=None,cloudflare_account_id='',
                groq_api_key=None,groq_free_tier_confirmed=False,asr_provider='faster_whisper')
    monkeypatch.setattr(main,'settings',cfg)
    return TestClient(main.app),cfg

def test_save_mask_isolation_and_clear(api):
    client,cfg=api
    alice={'X-Client-Id':'alice'};bob={'X-Client-Id':'bob'}
    response=client.put('/asr/settings/siliconflow',json={'api_key':'private-alice-key','make_default':True},headers=alice)
    assert response.status_code==200,response.text
    assert 'private-alice-key' not in response.text
    assert response.json()['default']=='siliconflow'
    assert next(p for p in response.json()['providers'] if p['id']=='siliconflow')['configured']
    assert not next(p for p in client.get('/asr/settings',headers=bob).json()['providers'] if p['id']=='siliconflow')['configured']
    assert client.get('/config',headers=alice).json()['asr']['default']=='siliconflow'
    from app.asr_settings import effective_settings
    assert effective_settings(cfg,'alice').siliconflow_api_key=='private-alice-key'
    assert effective_settings(cfg,'bob').siliconflow_api_key is None
    assert client.delete('/asr/settings/siliconflow',headers=bob).status_code==200
    assert effective_settings(cfg,'alice').siliconflow_api_key=='private-alice-key'
    assert client.delete('/asr/settings/siliconflow',headers=alice).status_code==200
    assert effective_settings(cfg,'alice').siliconflow_api_key is None

def test_blank_key_keeps_saved_secret_and_validation_never_echoes_it(api):
    client,cfg=api;headers={'X-Client-Id':'alice'}
    client.put('/asr/settings/siliconflow',json={'api_key':'private-saved-key'},headers=headers).raise_for_status()
    client.put('/asr/settings/siliconflow',json={'api_key':'','timeout_seconds':45},headers=headers).raise_for_status()
    from app.asr_settings import effective_settings
    assert effective_settings(cfg,'alice').siliconflow_api_key=='private-saved-key'
    assert effective_settings(cfg,'alice').asr_timeout_seconds==45
    response=client.put('/asr/settings/siliconflow',json={'api_key':'private-invalid-key','timeout_seconds':-1},headers=headers)
    assert response.status_code==422 and 'private-invalid-key' not in response.text

def test_groq_confirmation_and_cloudflare_validation(api):
    client,cfg=api;headers={'X-Client-Id':'alice'}
    assert client.put('/asr/settings/cloudflare',json={'api_token':'token','account_id':'../../other'},headers=headers).status_code==422
    response=client.put('/asr/settings/groq',json={'api_key':'private-groq-key'},headers=headers)
    assert response.status_code==200
    assert not next(p for p in response.json()['providers'] if p['id']=='groq')['configured']
    response=client.put('/asr/settings/groq',json={'free_tier_confirmed':True},headers=headers)
    assert next(p for p in response.json()['providers'] if p['id']=='groq')['configured']
    assert client.put('/asr/settings/qwen',json={'api_key':'no-paid-model'},headers=headers).status_code==422

def test_connection_check_never_posts_audio(api,monkeypatch):
    import httpx
    from app.adapters.multi_asr import UnifiedTranscriber
    client,cfg=api;headers={'X-Client-Id':'alice'}
    client.put('/asr/settings/siliconflow',json={'api_key':'private-saved-key'},headers=headers).raise_for_status()
    requests=[]
    def handle(request):
        requests.append(request)
        assert request.method=='GET'
        if 'pricing' in str(request.url):return httpx.Response(200,text='FunAudioLLM/SenseVoiceSmall 免费')
        assert request.headers['authorization']=='Bearer private-saved-key'
        return httpx.Response(200,json={'data':[]})
    monkeypatch.setattr(UnifiedTranscriber,'_client',lambda self:httpx.Client(transport=httpx.MockTransport(handle)))
    result=client.post('/asr/settings/siliconflow/check',headers=headers).json()
    assert result['ok'] and result['audio_uploaded'] is False and len(requests)==2
    assert 'private-saved-key' not in json.dumps(result)

def test_profile_is_applied_when_task_provider_is_pinned(api):
    client,cfg=api
    client.put('/asr/settings/siliconflow',json={'api_key':'private-key','make_default':True},headers={'X-Client-Id':'alice'}).raise_for_status()
    from app.adapters.multi_asr import pin_provider
    from app.schemas import AnalyzeRequest
    task=pin_provider(AnalyzeRequest(url='upload://audio.wav',client_id='alice'),cfg)
    assert task.asr_provider=='siliconflow'
    assert task.asr_require_timestamps is False
    timestamp_request=AnalyzeRequest(url='upload://audio.wav',client_id='alice',asr_require_timestamps=True)
    assert pin_provider(timestamp_request,cfg).asr_require_timestamps is True
    assert pin_provider(task,replace(cfg,asr_provider='groq')).asr_provider=='siliconflow'


@pytest.mark.parametrize("failure", [None, "authentication", "quota", "timeout", "input"])
def test_shared_asr_is_default_and_personal_key_can_fall_back(api, monkeypatch, failure):
    from app.adapters.asr import select_transcriber
    from app.adapters.multi_asr import ProviderError, UnifiedTranscriber, pin_provider
    from app.asr_settings import task_settings
    from app.schemas import AnalyzeRequest, TranscriptSegment

    client, cfg = api
    cfg = replace(cfg, siliconflow_api_key="server-key",
                  asr_shared_siliconflow_enabled=True)
    monkeypatch.setattr(main, "settings", cfg)
    alice = {"X-Client-Id": "alice"}
    bob = {"X-Client-Id": "bob"}
    client.put("/asr/settings/siliconflow", json={"api_key": "alice-key", "make_default": True}, headers=alice).raise_for_status()
    public = client.get("/asr/settings", headers=bob)
    assert public.json()["default"] == "siliconflow"
    assert public.json()["shared_fallback"] is True
    assert "server-key" not in public.text and "alice-key" not in public.text

    calls = []

    def transcribe(self, audio_path, task_id, reporter=None):
        key = self.settings.siliconflow_api_key
        calls.append(key)
        if key == "alice-key" and failure:
            raise ProviderError(failure, "synthetic primary failure")
        return [TranscriptSegment(text="sample transcript")]

    monkeypatch.setattr(UnifiedTranscriber, "transcribe", transcribe)

    def adapter(owner):
        request = pin_provider(AnalyzeRequest(url="upload://speech.wav", client_id=owner), cfg)
        return select_transcriber(task_settings(cfg, request), use_mock=False)

    adapter("bob").transcribe(Path("speech.wav"), "bob-task")
    assert calls == ["server-key"]
    calls.clear()
    personal = adapter("alice")
    if failure == "input":
        with pytest.raises(ProviderError, match="input"):
            personal.transcribe(Path("speech.wav"), "alice-task")
        assert calls == ["alice-key"]
    else:
        personal.transcribe(Path("speech.wav"), "alice-task")
        assert calls == (["alice-key", "server-key"] if failure else ["alice-key"])
        if failure:
            assert personal.diagnostics["asr_fallback_provider"] == "siliconflow"
            assert personal.timestamps is False


def test_shared_asr_fallback_reports_actual_provider_and_no_timestamps(api, monkeypatch, tmp_path):
    from app.adapters.groq_asr import GroqTranscriber
    from app.adapters.multi_asr import ProviderError, UnifiedTranscriber, pin_provider
    from app.asr_settings import task_settings
    from app.schemas import AnalysisMode, AnalyzeRequest, TranscriptSegment
    from app.workflow import analyze_media_file

    client, cfg = api
    cfg = replace(cfg, asr_provider="siliconflow", siliconflow_api_key="server-key",
                  asr_shared_siliconflow_enabled=True, tmp_dir=tmp_path/"tmp", results_dir=tmp_path/"results",
                  media_dir=tmp_path/"media")
    monkeypatch.setattr(main, "settings", cfg)
    client.put("/asr/settings/groq", json={
        "api_key": "alice-groq-key", "free_tier_confirmed": True, "make_default": True,
    }, headers={"X-Client-Id": "alice"}).raise_for_status()
    request = pin_provider(AnalyzeRequest(url="upload://speech.wav", client_id="alice",
                                          mode=AnalysisMode.transcript, use_mock=False), cfg)
    assert task_settings(cfg, request).groq_api_key == "alice-groq-key" and request.asr_require_timestamps

    def unavailable(*args, **kwargs):
        raise ProviderError("network", "synthetic Groq failure")

    def fallback(self, audio_path, task_id, reporter=None):
        assert self.settings.siliconflow_api_key == "server-key"
        assert not self.settings.asr_require_timestamps
        self.last_duration = 3
        return [TranscriptSegment(text="fallback transcript")]

    monkeypatch.setattr(GroqTranscriber, "transcribe", unavailable)
    monkeypatch.setattr(UnifiedTranscriber, "transcribe", fallback)
    path = tmp_path/"speech.wav"
    path.touch()
    result = analyze_media_file(request, "fallback-task", path, cfg)
    assert result.transcript == "fallback transcript"
    assert result.segments == []
    assert result.diagnostics["asr_provider"] == "siliconflow"
    assert result.diagnostics["asr_requested_provider"] == "groq"
    assert result.diagnostics["asr_timestamps"] is False


def test_saved_qwen_key_is_distinct_from_unavailable_offline_model(api, monkeypatch):
    client, cfg = api
    monkeypatch.setattr(main, 'settings', replace(cfg, faster_whisper_model_path=''))
    headers = {'X-Client-Id': 'alice'}
    url = '/asr/settings/siliconflow_qwen'
    saved = client.put(url, json={'api_key': 'private-qwen-key', 'paid_authorized': True}, headers=headers)
    saved.raise_for_status()
    config = saved.json()
    qwen = next(p for p in config['providers'] if p['id'] == 'siliconflow_qwen')
    assert config['fields']['siliconflow_qwen']['credential_saved']
    assert not qwen['configured']
    assert '时间戳' in qwen['configuration_issue'] and 'Whisper 模型' in qwen['configuration_issue']
    rejected = client.put(url, json={'make_default': True}, headers=headers)
    assert rejected.status_code == 422
    assert rejected.json()['detail'] == qwen['configuration_issue']
    check = client.post(url + '/check', headers=headers).json()
    assert not check['ok'] and not check['audio_uploaded']
    assert qwen['configuration_issue'] in check['message']


@pytest.mark.parametrize('fallback_state', ['authorized', 'denied', 'revoked'])
def test_missing_whisper_routes_authorized_qwen_task_to_free_sensevoice(api, monkeypatch, tmp_path, fallback_state):
    import shutil
    import wave

    import httpx

    from app.adapters.multi_asr import SF_MODEL, ProviderError, UnifiedTranscriber, pin_provider
    from app.asr_settings import SettingsUpdate, save_settings
    from app.schemas import AnalysisMode, AnalyzeRequest
    from app.workflow import analyze_media_file

    _, cfg = api
    cfg = replace(cfg, faster_whisper_model_path='', asr_shared_siliconflow_enabled=False,
                  tmp_dir=tmp_path/'tmp', results_dir=tmp_path/'results', media_dir=tmp_path/'media')
    save_settings(cfg, 'alice', 'siliconflow_qwen', SettingsUpdate(
        api_key='private-qwen-key', paid_authorized=True, fallback_authorized=True,
    ))
    request = pin_provider(AnalyzeRequest(
        url='upload://speech.wav', client_id='alice', mode=AnalysisMode.transcript, use_mock=False,
        asr_provider='siliconflow_qwen', asr_fallback_authorized=False if fallback_state == 'denied' else None,
    ), cfg)
    if fallback_state == 'revoked':
        save_settings(cfg, 'alice', 'siliconflow_qwen', SettingsUpdate(fallback_authorized=False))
    source = tmp_path/'speech.wav'
    with wave.open(str(source), 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', ''))
        wav.writeframes(b'\x01\x00' * 16000)

    requests = []

    def transport(request):
        requests.append(request.method)
        if request.method == 'GET':
            assert request.url.host == 'www.siliconflow.cn' and request.url.path == '/pricing'
            return httpx.Response(200, text=f'{SF_MODEL} 免费')
        assert request.url.host == 'api.siliconflow.cn' and request.url.path == '/v1/audio/transcriptions'
        assert request.headers['Authorization'] == 'Bearer private-qwen-key'
        assert SF_MODEL.encode() in request.content and b'Qwen/Qwen3-ASR-1.7B' not in request.content
        return httpx.Response(200, json={'text': '免费转写结果'})

    monkeypatch.setattr(UnifiedTranscriber, '_client', lambda self: httpx.Client(transport=httpx.MockTransport(transport)))
    monkeypatch.setattr('app.adapters.audio.FfmpegAudioPreprocessor.convert_to_wav16k',
                        lambda self, path, target: shutil.copyfile(path, target))
    if fallback_state != 'authorized':
        with pytest.raises(ProviderError, match='Qwen 时间戳依赖离线 Whisper'):
            analyze_media_file(request, 'qwen-task', source, cfg)
        assert requests == []
        return

    result = analyze_media_file(request, 'qwen-task', source, cfg)
    assert requests == ['GET', 'POST']
    assert result.transcript == '免费转写结果'
    assert result.segments == []
    assert result.diagnostics['asr_timestamps'] is False
    assert result.diagnostics['asr_provider'] == result.diagnostics['asr_fallback_provider'] == 'siliconflow'
    assert result.diagnostics['asr_requested_provider'] == 'siliconflow_qwen'
    assert result.diagnostics['asr_fallback_reason'] == 'offline_whisper_unavailable'


def test_qwen_with_authorized_free_fallback_can_be_selected_without_whisper(api, monkeypatch):
    client, cfg = api
    monkeypatch.setattr(main, 'settings', replace(cfg, faster_whisper_model_path=''))
    response = client.put('/asr/settings/siliconflow_qwen', headers={'X-Client-Id': 'alice'}, json={
        'api_key': 'private-qwen-key', 'paid_authorized': True, 'fallback_authorized': True, 'make_default': True,
    })
    response.raise_for_status()
    config = response.json()
    qwen = next(p for p in config['providers'] if p['id'] == 'siliconflow_qwen')
    assert config['default'] == 'siliconflow_qwen'
    assert not qwen['configured'] and qwen['fallback_available']
    assert 'Whisper' in qwen['configuration_issue']


def test_qwen_connection_check_verifies_free_fallback_without_audio(api, monkeypatch):
    import httpx

    from app.adapters.multi_asr import SF_MODEL, UnifiedTranscriber

    client, cfg = api
    monkeypatch.setattr(main, 'settings', replace(cfg, faster_whisper_model_path=''))
    url = '/asr/settings/siliconflow_qwen'
    headers = {'X-Client-Id': 'alice'}
    client.put(url, headers=headers, json={
        'api_key': 'private-qwen-key', 'paid_authorized': True, 'fallback_authorized': True,
    }).raise_for_status()
    checks = []

    def transport(request):
        assert request.method == 'GET'
        checks.append(request.url.path)
        if request.url.path == '/pricing':
            return httpx.Response(200, text=f'{SF_MODEL} 免费')
        assert request.headers['Authorization'] == 'Bearer private-qwen-key'
        return httpx.Response(200, json={'data': [{'id': SF_MODEL}]})

    monkeypatch.setattr(UnifiedTranscriber, '_client', lambda self: httpx.Client(transport=httpx.MockTransport(transport)))
    result = client.post(url + '/check', headers=headers).json()
    assert result['ok'] and not result['audio_uploaded']
    assert checks == ['/pricing', '/v1/models']
    assert 'SenseVoiceSmall' in result['message']


def test_paid_provider_requires_own_key_and_account_scoped_consent(api,monkeypatch,tmp_path):
    client,cfg=api;alice={'X-Client-Id':'alice'};bob={'X-Client-Id':'bob'}
    model=tmp_path/'base';model.mkdir();(model/'model.bin').touch()
    cfg=replace(cfg,faster_whisper_model_path=str(model))
    monkeypatch.setattr(main,'settings',cfg)
    monkeypatch.setattr('app.adapters.multi_asr.importlib.util.find_spec',lambda name:True)
    assert client.put('/asr/settings/siliconflow_qwen',json={'api_key':'private-qwen-key','make_default':True},headers=alice).status_code==422
    result=client.put('/asr/settings/siliconflow_qwen',json={'api_key':'private-qwen-key','paid_authorized':True,'fallback_authorized':True,'make_default':True},headers=alice)
    assert result.status_code==200,result.text
    assert 'private-qwen-key' not in result.text and result.json()['default']=='siliconflow_qwen'
    from app.asr_settings import task_settings,effective_settings
    from app.adapters.multi_asr import pin_provider
    from app.schemas import AnalyzeRequest
    task=pin_provider(AnalyzeRequest(url='upload://speech.wav',client_id='alice'),cfg)
    assert task.asr_paid_authorized and task.asr_fallback_authorized
    active=task_settings(cfg,task)
    assert active.qwen_asr_api_key=='private-qwen-key' and active.qwen_asr_authorized
    assert not effective_settings(cfg,'bob').qwen_asr_authorized
    assert not client.get('/asr/settings',headers=bob).json()['fields']['siliconflow_qwen']['credential_saved']
    revoked=client.put('/asr/settings/siliconflow_qwen',json={'paid_authorized':False,'make_default':True},headers=alice)
    assert revoked.status_code==200 and revoked.json()['default']=='faster_whisper'
    assert not task_settings(cfg,task).qwen_asr_authorized
    assert not task_settings(cfg,task.model_copy(update={'asr_paid_authorized':False})).qwen_asr_authorized
    client.delete('/asr/settings/siliconflow_qwen',headers=alice).raise_for_status()
    assert effective_settings(cfg,'alice').qwen_asr_api_key is None


def test_signed_account_cannot_inherit_shared_paid_credentials(tmp_path):
    from app.asr_settings import effective_settings,save_settings,SettingsUpdate
    cfg=replace(Settings(),db_path=tmp_path/'db',qwen_asr_api_key='server-only-key',qwen_asr_authorized=True,qwen_fallback_authorized=True)
    owner='account:'+'a'*32
    save_settings(cfg,owner,'siliconflow_qwen',SettingsUpdate(paid_authorized=True,fallback_authorized=True))
    assert effective_settings(cfg,owner).qwen_asr_api_key is None
