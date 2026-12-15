from dataclasses import replace
from pathlib import Path
import wave
import httpx
import pytest
from app.config import Settings
from app.adapters.multi_asr import ProviderError, UnifiedTranscriber, provider_catalog

def audio(tmp_path):
    p=tmp_path/'speech.wav'
    with wave.open(str(p),'wb') as w:w.setparams((1,2,16000,0,'NONE',''));w.writeframes(b'\0\0'*16000)
    return p

class Preprocessor:
    def convert_to_wav16k(self,source,target):target.write_bytes(source.read_bytes());return target

def engine(tmp_path,provider,handler,**kwargs):
    cfg=replace(Settings(),asr_provider=provider,siliconflow_api_key='private-sf-key',cloudflare_api_token='private-cf-key',cloudflare_account_id='a'*32,**kwargs)
    result=UnifiedTranscriber(cfg,Preprocessor())
    result._client=lambda:httpx.Client(transport=httpx.MockTransport(handler))
    return result

def test_paid_qwen_model_is_blocked_before_network_or_upload(tmp_path):
    e=engine(tmp_path,'siliconflow',lambda r:pytest.fail('paid request attempted'),siliconflow_asr_model='Qwen/Qwen3-ASR-1.7B',asr_require_timestamps=False)
    with pytest.raises(ProviderError,match='免费') as error:e.transcribe(audio(tmp_path),'job')
    assert error.value.category=='cost_policy'

def test_text_only_provider_rejects_timestamps_before_upload(tmp_path):
    e=engine(tmp_path,'siliconflow',lambda r:pytest.fail('capability failure uploaded audio'))
    with pytest.raises(ProviderError) as error:e.transcribe(audio(tmp_path),'job')
    assert error.value.category=='capability'

def test_sensevoice_contract_and_no_fake_timestamps(tmp_path):
    calls=[]
    def handle(r):
        calls.append(r)
        if r.method=='GET':return httpx.Response(200,text='FunAudioLLM/SenseVoiceSmall 输入 免费')
        assert b'FunAudioLLM/SenseVoiceSmall' in r.content and b'filename=' in r.content
        return httpx.Response(200,json={'text':'真实语音测试'})
    e=engine(tmp_path,'siliconflow',handle,asr_require_timestamps=False)
    assert e.transcribe(audio(tmp_path),'job')[0].text=='真实语音测试'
    assert not e.timestamps and len([r for r in calls if r.method=='POST'])==1

@pytest.mark.parametrize('status,category',[(401,'authentication'),(403,'access'),(429,'quota'),(503,'upstream')])
def test_cloud_failure_never_retries_audio_or_switches_provider(tmp_path,status,category):
    calls=[]
    def handle(r):
        calls.append(r)
        if r.method=='GET':return httpx.Response(200,text='FunAudioLLM/SenseVoiceSmall 免费')
        return httpx.Response(status,json={'error':{'message':'private-sf-key'}})
    e=engine(tmp_path,'siliconflow',handle,asr_require_timestamps=False)
    with pytest.raises(ProviderError) as error:e.transcribe(audio(tmp_path),'job')
    assert error.value.category==category and 'private-sf-key' not in str(error.value)
    assert len([r for r in calls if r.method=='POST'])==1

def test_cloudflare_paid_or_unknown_plan_cannot_upload(tmp_path):
    for plan in ['Workers Paid','Unrelated Free']:
        def handle(r):
            assert r.method=='GET'
            return httpx.Response(200,json={'success':True,'result':[{'rate_plan':{'name':plan}}]})
        e=engine(tmp_path,'cloudflare',handle)
        with pytest.raises(ProviderError) as error:e.transcribe(audio(tmp_path),'job')
        assert error.value.category=='cost_policy'

def test_cloudflare_verified_free_plan_parses_real_segment_schema(tmp_path):
    def handle(r):
        if r.method=='GET':return httpx.Response(200,json={'success':True,'result':[{'rate_plan':{'id':'workers_free','name':'Workers Free'}}]})
        assert '/ai/run/@cf/openai/whisper-large-v3-turbo' in str(r.url)
        return httpx.Response(200,json={'success':True,'result':{'text':'测试','segments':[{'start':0.1,'end':0.8,'text':'测试'}]}})
    segments=engine(tmp_path,'cloudflare',handle).transcribe(audio(tmp_path),'job')
    assert segments[0].start==0.1 and segments[0].end==0.8

def test_network_timeout_is_classified_and_not_repeated(tmp_path):
    def handle(r):raise httpx.ReadTimeout('secret',request=r)
    e=engine(tmp_path,'siliconflow',handle,asr_require_timestamps=False)
    with pytest.raises(ProviderError) as error:e.transcribe(audio(tmp_path),'job')
    assert error.value.category=='timeout' and 'secret' not in str(error.value)

def test_local_timeout_stops_process_without_cloud_fallback(tmp_path,monkeypatch):
    import subprocess
    monkeypatch.setattr('app.adapters.multi_asr.importlib.util.find_spec', lambda name: True)
    model=tmp_path/'model';model.mkdir();(model/'model.bin').touch()
    e=engine(tmp_path,'faster_whisper',lambda r:pytest.fail('offline ASR made HTTP request'),faster_whisper_model_path=str(model))
    def stop(args,**kwargs):
        assert kwargs['env']['HF_HUB_OFFLINE']=='1' and kwargs['timeout']>0
        raise subprocess.TimeoutExpired(args,1)
    monkeypatch.setattr('app.adapters.multi_asr._run_local_worker',stop)
    with pytest.raises(ProviderError) as error:e.transcribe(audio(tmp_path),'job')
    assert error.value.category=='timeout'

def test_strict_free_mode_blocks_legacy_paid_or_unverified_cloud():
    from app.adapters.asr import select_transcriber
    from app.errors import ExternalDependencyError
    for provider in ['paraformer','groq']:
        with pytest.raises(ExternalDependencyError,match='免费'):
            select_transcriber(replace(Settings(),asr_provider=provider,asr_free_only=True,groq_free_tier_confirmed=False),False)

def test_default_provider_is_pinned_before_later_config_changes(tmp_path):
    from app.adapters.multi_asr import pin_provider
    from app.schemas import AnalyzeRequest
    request=AnalyzeRequest(url='upload://speech.wav')
    settings = Settings(db_path=tmp_path / "tasks.db", auth_password_hash=None,
                        asr_shared_siliconflow_enabled=False)
    first=pin_provider(request,replace(settings,asr_provider='faster_whisper'))
    assert first.asr_provider=='faster_whisper' and request.asr_provider is None
    assert pin_provider(first,replace(settings,asr_provider='siliconflow')).asr_provider=='faster_whisper'

def test_semaphore_wait_is_subtracted_from_process_timeout(tmp_path,monkeypatch):
    import app.adapters.multi_asr as module
    from types import SimpleNamespace
    times=iter([0.0,9.0])
    monkeypatch.setattr(module,'monotonic',lambda:next(times))
    monkeypatch.setattr(module,'_LOCAL_GATE',SimpleNamespace(acquire=lambda **kwargs:True,release=lambda:None))
    def run(*args,**kwargs):
        assert kwargs['timeout']==1.0
        return SimpleNamespace(returncode=0,stdout=b'{"segments":[]}')
    monkeypatch.setattr(module,'_run_local_worker',run)
    e=engine(tmp_path,'faster_whisper',lambda r:pytest.fail('cloud request'))
    e._recognize(None,audio(tmp_path),10)


@pytest.mark.parametrize('payload', [
    'null', '[null]', '{"turns": []}', '[[0, 0.5, 0], [0.5, 1, []]]',
])
def test_malformed_speaker_output_keeps_transcript_and_cleans_temporary_audio(tmp_path, monkeypatch, payload):
    import app.adapters.multi_asr as module
    from types import SimpleNamespace

    e = engine(tmp_path, 'faster_whisper', lambda _: pytest.fail('unexpected HTTP'), speaker_model_dir='model')
    monkeypatch.setattr(e, '_preflight', lambda _: None)
    monkeypatch.setattr(e, '_recognize', lambda *a, **kw: {'segments': [
        {'start': 0, 'end': 0.5, 'text': '第一句。'}, {'start': 0.5, 'end': 1, 'text': '第二句。'},
    ]})
    monkeypatch.setattr(module, '_run_local_worker', lambda *a, **kw: SimpleNamespace(returncode=0, stdout=payload))
    original = audio(tmp_path)

    segments = e.transcribe(original, 'bad-speakers')

    assert [s.text for s in segments] == ['第一句。', '第二句。']
    assert [(s.start, s.end, s.speaker) for s in segments] == [(0, 0.5, None), (0.5, 1, None)]
    assert e.diagnostics['speaker_diarization'] == 'unavailable'
    assert list(tmp_path.glob('*.wav')) == [original]


def test_inference_does_not_round_up_the_remaining_task_budget(tmp_path, monkeypatch):
    import app.adapters.multi_asr as module
    from types import SimpleNamespace

    clock = [0.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    e = engine(tmp_path, 'faster_whisper', lambda _: pytest.fail('unexpected HTTP'), asr_task_timeout_seconds=10)
    monkeypatch.setattr(e, '_preflight', lambda _: None)

    def convert(source, target):
        target.write_bytes(source.read_bytes())
        clock[0] = 9.75
        return target

    def run(*args, **kwargs):
        assert kwargs['timeout'] == 0.25
        return SimpleNamespace(returncode=0, stdout='{"segments":[{"start":0,"end":1,"text":"原文"}]}')

    monkeypatch.setattr(e.preprocessor, 'convert_to_wav16k', convert)
    monkeypatch.setattr(module, '_run_local_worker', run)
    assert e.transcribe(audio(tmp_path), 'small-budget')[0].text == '原文'


@pytest.mark.parametrize('outcome', ['success', 'timeout', 'process_error'])
def test_whole_recording_speakers_keep_chunk_offsets_and_cleanup(tmp_path, monkeypatch, outcome):
    import json
    import subprocess
    import app.adapters.multi_asr as module
    from types import SimpleNamespace

    e = engine(tmp_path, 'faster_whisper', lambda _: pytest.fail('unexpected HTTP'),
               speaker_model_dir='model', asr_task_timeout_seconds=30)
    monkeypatch.setattr(e, '_preflight', lambda _: None)
    monkeypatch.setattr(e, '_recognize', lambda *a, **kw: {
        'segments': [{'start': 0.2, 'end': 0.8, 'text': '同一个人的原话。'}],
    })
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        with wave.open(args[-1]) as source:
            assert source.getnframes() / source.getframerate() == 61
        assert 0 < kwargs['timeout'] <= 30
        if outcome == 'timeout':
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])
        return SimpleNamespace(returncode=1 if outcome == 'process_error' else 0,
                               stdout=json.dumps([[0, 61, 8]]))

    monkeypatch.setattr(module, '_run_local_worker', run)
    original = tmp_path / 'long.wav'
    with wave.open(str(original), 'wb') as source:
        source.setparams((1, 2, 16000, 0, 'NONE', ''))
        source.writeframes(b'\0\0' * 16000 * 61)

    segments = e.transcribe(original, 'whole-recording')

    assert len(calls) == 1
    assert [(s.start, s.end) for s in segments] == [(0.2, 0.8), (60.2, 60.8)]
    assert [s.speaker for s in segments] == (['讲话人 1', '讲话人 1'] if outcome == 'success' else [None, None])
    assert e.diagnostics['speaker_diarization'] == ('completed' if outcome == 'success' else 'unavailable')
    assert list(tmp_path.glob('*.wav')) == [original]


@pytest.mark.parametrize('duration,remaining', [(1, 0.5), (3601, 100)])
def test_speaker_work_respects_remaining_budget_and_duration_cap(tmp_path, monkeypatch, duration, remaining):
    import app.adapters.multi_asr as module
    from app.schemas import TranscriptSegment

    monkeypatch.setattr(module, 'monotonic', lambda: 0)
    monkeypatch.setattr(module, '_run_local_worker', lambda *a, **kw: pytest.fail('speaker budget was exceeded'))
    e = engine(tmp_path, 'faster_whisper', lambda _: pytest.fail('unexpected HTTP'))
    e.last_duration = duration
    segments = [TranscriptSegment(start=0, end=1, text='原文')]

    e._label_speakers(tmp_path / 'unused.wav', segments, remaining)

    assert segments[0].speaker is None
    assert e.diagnostics['speaker_diarization'] == 'budget_exceeded'


def test_bad_speaker_output_preserves_existing_voice_metadata(tmp_path, monkeypatch):
    import app.adapters.multi_asr as module
    from app.schemas import TranscriptSegment
    from types import SimpleNamespace

    monkeypatch.setattr(module, 'monotonic', lambda: 0)
    monkeypatch.setattr(module, '_run_local_worker', lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout='[[0, 0.5, 0], [0.5, 1, []]]'))
    e = engine(tmp_path, 'faster_whisper', lambda _: pytest.fail('unexpected HTTP'))
    e.last_duration = 1
    segments = [
        TranscriptSegment(start=0, end=0.5, text='原文一', speaker='主持人', cue_voices=['主持人', '嘉宾']),
        TranscriptSegment(start=0.5, end=1, text='原文二', cue_voices=['嘉宾']),
    ]

    e._label_speakers(tmp_path / 'unused.wav', segments, 10)

    assert [s.speaker for s in segments] == ['主持人', None]
    assert [s.cue_voices for s in segments] == [['主持人', '嘉宾'], ['嘉宾']]
    assert [s.text for s in segments] == ['原文一', '原文二']
    assert e.diagnostics['speaker_diarization'] == 'unavailable'
