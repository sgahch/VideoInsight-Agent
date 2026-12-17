import json
from pathlib import Path
import threading
from types import SimpleNamespace
import wave

import httpx
import pytest

from app.adapters import multi_asr as multi
from app.adapters.paid_asr import PaidQwenTranscriber, QWEN_MODEL
from app.config import Settings
from app.schemas import AnalyzeRequest
from app.task_control import TaskInterrupted, execution_registry


def recording(tmp_path, seconds=3):
    path = tmp_path / 'speech.wav'
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        for i in range(seconds):
            out.writeframes(bytes([i % 255 + 1, 1]) * 16000)
    return path


def qwen(**options):
    defaults = dict(
        asr_provider='siliconflow_qwen', asr_require_timestamps=False,
        qwen_asr_api_key='private-key', qwen_asr_chunk_seconds=1,
        qwen_asr_authorized=True, qwen_fallback_authorized=True,
        siliconflow_api_key='free-key', siliconflow_asr_max_workers=1,
        siliconflow_asr_upload_format='wav',
    )
    defaults.update(options)
    return Settings(**defaults)


def reporter(events):
    return SimpleNamespace(mark_transcribe_started=lambda *args: events.append(('start', *args)),
                           on_transcribe_chunk=lambda *args: events.append(args))


def test_plain_text_available_without_whisper_and_pinned(tmp_path):
    cfg = qwen(db_path=tmp_path / 'tasks.db')
    entry = next(p for p in multi.provider_catalog(cfg) if p['id'] == cfg.asr_provider)
    assert not entry['configured'] and entry['plain_text_available']
    req = AnalyzeRequest(url='upload://a.wav', asr_provider=cfg.asr_provider, asr_require_timestamps=False)
    assert multi.pin_provider(req, cfg).asr_require_timestamps is False


@pytest.mark.parametrize('failure', [None, 1, 2])
def test_plain_qwen_chunking_and_authorized_fallback(tmp_path, monkeypatch, failure):
    engine = PaidQwenTranscriber(qwen())
    source = recording(tmp_path)
    events, uploads, checks = [], [], []
    monkeypatch.setattr(engine.local, 'transcribe', lambda *a, **kw: pytest.fail('Whisper started'))

    def handle(r):
        if r.method == 'GET':
            assert r.url.path == '/pricing' and 'authorization' not in r.headers
            checks.append(True)
            return httpx.Response(200, text=multi.SF_MODEL + ' 免费')
        assert str(r.url) == 'https://api.siliconflow.cn/v1/audio/transcriptions'
        paid = QWEN_MODEL.encode() in r.content
        assert r.headers['Authorization'] == ('Bearer private-key' if paid else 'Bearer free-key')
        if not paid:
            assert checks and multi.SF_MODEL.encode() in r.content
        sample = r.content[r.content.index(b'data', r.content.index(b'RIFF')) + 8]
        uploads.append((paid, sample))
        if paid and sample == failure:
            return httpx.Response(429, text='private-key upstream-secret')
        return httpx.Response(200, json={'text': str(sample)})

    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    result = engine.transcribe(source, 'plain', reporter(events))
    paid = failure - 1 if failure else 3
    assert uploads == ([(True, i) for i in range(1, (failure or 3) + 1)] +
                       [(False, i) for i in range(paid + 1, 4)])
    assert len(checks) == int(bool(failure))
    assert [s.model_dump(exclude_unset=True) for s in result] == [{'text': str(i)} for i in range(1, 4)]
    assert events == [('start', 3, 3), (1, 3), (2, 3), (3, 3)]
    d = engine.diagnostics
    assert not engine.timestamps and d['asr_timestamp_source'] is None and d['asr_worker_starts'] == 0
    assert d['asr_provider'] == ('siliconflow_qwen' if paid else 'siliconflow')
    assert d['asr_paid_segments'] == paid and d['asr_fallback_segments'] == 3 - paid
    assert d['asr_fallback_provider'] == ('siliconflow' if failure else None)
    assert d['asr_cloud_requests'] == len(uploads) and d['asr_rate_limit_count'] == int(bool(failure))
    assert d['asr_mixed_fallback'] == (failure == 2)
    assert d['asr_fallback_ratio'] == round((3 - paid) / 3, 4)
    assert 'private-key' not in str(d) and 'upstream-secret' not in str(d)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('revoke', ['paid', 'fallback', 'during_preflight', 'price', 'pause'])
def test_plain_stops_before_next_upload(tmp_path, revoke):
    consent = [True, False if revoke == 'paid' else True]
    engine = PaidQwenTranscriber(qwen(asr_authorization_check=lambda: tuple(consent)))
    source = recording(tmp_path)
    calls = []

    def handle(r):
        calls.append(r.method)
        if revoke == 'paid':
            consent[0] = False
            return httpx.Response(200, json={'text': 'first'})
        if revoke == 'pause':
            execution_registry.request_stop('stop', 'paused')
            return httpx.Response(200, json={'text': 'first'})
        if r.method == 'GET':
            consent[1] = revoke != 'during_preflight'
            return httpx.Response(200, text=multi.SF_MODEL + (' ¥1' if revoke == 'price' else ' 免费'))
        if revoke == 'fallback':
            consent[1] = False
        return httpx.Response(503, text='upstream-secret')

    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    handle_id = execution_registry.begin('stop', 1)
    try:
        with pytest.raises(TaskInterrupted if revoke == 'pause' else multi.ProviderError) as err:
            engine.transcribe(source, 'stop')
        assert 'upstream-secret' not in str(err.value)
        assert calls == (['POST', 'GET'] if revoke in ('during_preflight', 'price') else ['POST'])
        assert list(tmp_path.iterdir()) == [source]
    finally:
        execution_registry.end(handle_id)


def test_timeline_uses_one_conversion_one_worker_and_real_control_id(tmp_path, monkeypatch):
    source = recording(tmp_path, 121)
    conversions, workers, calls, events = [], [], [], []
    monkeypatch.setattr(multi, 'offline_configuration_issue', lambda _: None)
    monkeypatch.setattr('app.adapters.paid_asr.offline_configuration_issue', lambda _: None)

    def convert(src, dst, *, timeout_seconds):
        assert 0 < timeout_seconds <= 600
        conversions.append(dst)
        dst.write_bytes(src.read_bytes())

    def batch(args, **kw):
        workers.append(kw['task_id'])
        assert args[-3] == '--batch-manifest' and kw['expected_chunks'] == 3
        paths = json.loads(Path(args[-1]).read_text(encoding='utf-8'))['chunks']
        assert len(paths) == 3 and all('real-timeline-asr-' in p for p in paths)
        assert kw['env']['FASTER_WHISPER_CPU_THREADS'] == '5'
        for i in range(3):
            kw['on_chunk']({'device': 'cpu', 'segments': [{'start': 0, 'end': 1, 'text': 'local'}],
                            'model_load_seconds': 2 if not i else 0, 'inference_seconds': 1})
            assert events[-1] == (i + 1, 6)

    def handle(r):
        calls.append(r.method)
        return httpx.Response(200, json={'text': 'paid'}) if len(calls) == 1 else httpx.Response(429)

    monkeypatch.setattr(multi, '_run_local_whisper_batch', batch)
    cfg = Settings(asr_provider='siliconflow_qwen', asr_task_timeout_seconds=600, offline_asr_cpu_threads=5,
                   qwen_asr_authorized=True, qwen_asr_api_key='private', qwen_fallback_authorized=True)
    engine = PaidQwenTranscriber(cfg, SimpleNamespace(convert_to_wav16k=convert))
    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    result = engine.transcribe(source, 'real', reporter(events))
    assert [(s.start, s.end, s.text) for s in result] == [(0, 1, 'paid'), (60, 61, 'local'), (120, 121, 'local')]
    assert len(conversions) == 1 and workers == ['real'] and list(tmp_path.iterdir()) == [source]
    d = engine.diagnostics
    assert d['asr_mixed_fallback'] and d['asr_fallback_ratio'] == 0.6667 and d['asr_total_segments'] == 3
    assert d['asr_worker_starts'] == d['asr_rate_limit_count'] == 1
    assert d['asr_model_load_seconds'] == 2 and d['asr_inference_seconds'] == 3
    assert d['asr_cloud_requests'] == len(calls) == 2
    for stage in ('timeline', 'cloud', 'convert', 'queue'):
        assert d[f'asr_{stage}_seconds'] >= 0


def sensevoice(**kwargs):
    return multi.UnifiedTranscriber(Settings(asr_provider='siliconflow', siliconflow_api_key='secret',
                                             asr_require_timestamps=False, **kwargs))


def test_revoke_on_open_blocks_post(tmp_path, monkeypatch):
    path = recording(tmp_path)
    consent = [True, True]
    engine = PaidQwenTranscriber(qwen(asr_authorization_check=lambda: tuple(consent)))
    engine._next_upload = 0
    original = Path.open
    posts = []

    def revoke(file, *args, **kwargs):
        stream = original(file, *args, **kwargs)
        if file == path:
            consent[0] = False
        return stream

    def handle(request):
        posts.append(request.method)
        return httpx.Response(200, json={'text': 'sent'})

    monkeypatch.setattr(Path, 'open', revoke)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(multi.ProviderError, match='cost_policy'):
            engine._upload(client, path, 'revoked', multi.monotonic() + 10)
    assert not consent[0] and posts == []


@pytest.fixture(scope='module')
def pricing_client():
    # Exercise the normal HTTPTransport cache path, with _request replaced below.
    with sensevoice()._client() as client:
        yield client


@pytest.mark.parametrize('page', [
    *(multi.SF_MODEL + ' ' + entry for entry in (
        '0.5 CNY/min OtherModel 免费', 'Other/Model 免费', '0.5 元 免费', '3 / min 免费',
        'USD 1 免费', '免费额度后 0.5 CNY/min', '免费 $1/min', '非免费', '不免费', '无免费',
        '免费试用后', '超出免费', '免费后', '免费 1/min', '免费 CNY/min', '免费 付费', '免费 收费',
        '<br/>免费', '</div>免费', '\n免费')),
    '<tr><td>FunAudioLLM/SenseVoiceSmall</td><td></td></tr><tr><td>OtherModel</td><td>免费</td></tr>',
    '<div class="PricingSection_row__fa4eh"><div>FunAudioLLM/SenseVoiceSmall</div><div></div></div>'
    '<div class="PricingSection_row__fa4eh"><div>OtherModel</div><div>免费</div></div>',
    '<div class="PricingSection_row__fa4eh"><div>FunAudioLLM/SenseVoiceSmall</div><div>¥ 0.50</div></div>'
    '<div class="PricingSection_row__fa4eh"><div>OtherModel</div><div>免费</div></div>',
])
def test_unverified_price_never_cached(monkeypatch, pricing_client, page):
    monkeypatch.setattr(multi, '_PRICING_CACHE', {})
    engine = sensevoice(siliconflow_pricing_cache_seconds=60)
    monkeypatch.setattr(engine, '_request', lambda *args: httpx.Response(200, text=page))
    with pytest.raises(multi.ProviderError, match='cost_policy'):
        engine._preflight(pricing_client)
    assert not multi._PRICING_CACHE


@pytest.mark.parametrize('page', [
    'FunAudioLLM/SenseVoiceSmall 输入 免费',
    '<tr><td>FunAudioLLM/SenseVoiceSmall</td><td>输入</td><td>免费</td></tr>',
    '<div class="PricingSection_row__fa4eh PricingSection_mediaRow___DAYD">'
    '<div class="PricingSection_priceCell__Nxis6">'
    '<a href="https://cloud.siliconflow.cn/models?target=FunAudioLLM%2FSenseVoiceSmall">SenseVoiceSmall</a>'
    '<div class="PricingSection_identifier__t6J_9">FunAudioLLM/SenseVoiceSmall</div></div>'
    '<div class="PricingSection_billingCell__pH6W_"><div class="PricingSection_cell__eAK3f">'
    '<span>输入 UTF-8 字节</span><span>每千字符（UTF-8）</span><span>免费</span></div></div></div>'
    '</section><section><h2>视频模型</h2><div class="PricingSection_row__fa4eh">MiniMax ¥ 0.50</div>',
])
def test_free_price_same_row(monkeypatch, page):
    engine = sensevoice()
    monkeypatch.setattr(engine, '_request', lambda *args: httpx.Response(200, text=page))
    engine._verify_free_price(None)


def test_fallback_timeout_drops_authenticated_quota_error(tmp_path):
    engine = PaidQwenTranscriber(qwen())
    calls = []

    def handle(request):
        calls.append(request.method)
        if request.method == 'POST':
            assert request.headers['Authorization'] == 'Bearer private-key'
            return httpx.Response(429)
        request.headers['Authorization'] = 'Bearer private-key'
        raise httpx.ReadTimeout('private-key', request=request)

    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(multi.ProviderError) as err:
        engine.transcribe(recording(tmp_path), 'nested')
    assert calls == ['POST', 'GET'] and err.value.category == 'timeout'
    assert err.value.__context__ is None and err.value.__cause__ is None
    assert 'private-key' not in repr((err.value.args, vars(err.value)))
    assert not any(isinstance(v, (httpx.Request, httpx.Response, BaseException)) for v in vars(err.value).values())


def test_failure_during_metrics_lock_aborts_post(tmp_path, monkeypatch):
    engine = sensevoice(siliconflow_asr_max_workers=2)
    recognize = engine._recognize
    waiting = threading.Event()
    posts = []
    path = recording(tmp_path)

    class Gate:
        def __enter__(self):
            waiting.set()
            assert self.failed.wait(3)

        def __exit__(self, *args):
            pass

    gate = Gate()

    def interleave(client, index, timeout, **kwargs):
        if index == 1:
            assert waiting.wait(3)
            raise RuntimeError('chunk 1')
        gate.failed = kwargs['failed']
        return recognize(client, path, timeout, **kwargs)

    def handle(request):
        posts.append((request.method, gate.failed.is_set()))
        return httpx.Response(200, json={'text': 'sent'})

    monkeypatch.setattr(engine, '_metrics_lock', gate)
    monkeypatch.setattr(engine, '_recognize', interleave)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(RuntimeError, match='chunk 1'):
        engine._transcribe_chunks(client, range(2), 'gate', multi.monotonic() + 10, None)
    assert waiting.is_set() and posts == []
    assert engine.diagnostics['asr_cloud_requests'] == 0


@pytest.mark.parametrize('failure', [httpx.ReadTimeout, httpx.ConnectError])
def test_request_drops_secret_context(failure):
    def handle(request):
        assert request.headers['Authorization'] == 'Bearer secret-token'
        raise failure('failed', request=request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(multi.ProviderError) as err:
        sensevoice()._request(client, 'POST', 'https://example.org', headers={'Authorization': 'Bearer secret-token'})
    assert err.value.__context__ is None and err.value.__cause__ is None


def test_parallel_failure_before_replacement(monkeypatch):
    engine = sensevoice(siliconflow_asr_max_workers=2)
    started, submitted = [], []
    barrier = threading.Barrier(2, timeout=3)
    wait = multi.wait

    class Pool(multi.ThreadPoolExecutor):
        def submit(self, fn, index):
            submitted.append(index)
            return super().submit(fn, index)

    def recognize(client, index, *args, **kwargs):
        started.append(index)
        if index < 2:
            barrier.wait()
        if index == 1:
            raise RuntimeError('chunk 1')
        return {'text': 'ok'}

    def success_first(pending, **kwargs):
        # Expose only chunk 0 to the coordinator, after chunk 1 already failed.
        done, remaining = wait(pending, timeout=4)
        assert not remaining
        if 0 in pending.values():
            first = {f for f in done if pending[f] == 0}
            return first, done - first
        return done, remaining

    monkeypatch.setattr(multi, 'ThreadPoolExecutor', Pool)
    monkeypatch.setattr(multi, 'wait', success_first)
    monkeypatch.setattr(engine, '_recognize', recognize)
    with pytest.raises(RuntimeError, match='chunk 1'):
        engine._transcribe_chunks(None, range(3), 'race', multi.monotonic() + 10, None)
    assert submitted == [0, 1] and sorted(started) == [0, 1]


def test_batch_manifest_short_argv_and_cleanup_on_error(tmp_path, monkeypatch):
    engine = multi.UnifiedTranscriber(Settings(asr_provider='faster_whisper'))
    chunks = [tmp_path / ('音频' + 'x' * 160 + str(i) + '.wav') for i in range(200)]

    def batch(args, **kwargs):
        assert len(args) == 6 and args[3] == '--batch-manifest'
        manifest = Path(args[-1])
        assert manifest.parent == tmp_path
        assert json.loads(manifest.read_text(encoding='utf-8')) == {'chunks': list(map(str, chunks))}
        raise RuntimeError('worker failure')

    monkeypatch.setattr(multi, '_run_local_whisper_batch', batch)
    with pytest.raises(RuntimeError, match='worker failure'):
        engine._transcribe_chunks(None, chunks, 'manifest', multi.monotonic() + 10, None)
    assert not list(tmp_path.iterdir())


def test_price_cache_expires_and_never_caches_failure_or_mock(monkeypatch):
    now, calls = [10], []
    monkeypatch.setattr(multi, 'monotonic', lambda: now[0])
    monkeypatch.setattr(multi, '_PRICING_CACHE', {})

    def price(*args, **kwargs):
        calls.append(now[0])
        return httpx.Response(200, text=multi.SF_MODEL + (' 免费' if now[0] == 10 else ' ¥1'))

    engine = sensevoice(siliconflow_pricing_cache_seconds=5)
    monkeypatch.setattr(engine, '_request', price)
    with engine._client() as client:
        engine._preflight(client)
        now[0] = 14
        engine._preflight(client)
        assert calls == [10]
        with httpx.Client(transport=httpx.MockTransport(price)) as mock:
            with pytest.raises(multi.ProviderError):
                engine._preflight(mock)
        now[0] = 15
        for _ in range(2):
            with pytest.raises(multi.ProviderError):
                engine._preflight(client)
    assert calls == [10, 14, 15, 15]


@pytest.mark.parametrize('fail', [False, True])
def test_sensevoice_bounded_parallelism_and_order(tmp_path, monkeypatch, fail):
    engine = sensevoice(siliconflow_asr_chunk_seconds=30, siliconflow_asr_max_workers=2,
                        siliconflow_asr_upload_format='wav')
    source = recording(tmp_path, 121)
    calls, events = [], []
    started = threading.Event()
    release = threading.Event()

    def handle(r):
        if r.method == 'GET':
            return httpx.Response(200, text=multi.SF_MODEL + ' 免费')
        index = r.content[r.content.index(b'data', r.content.index(b'RIFF')) + 8]
        calls.append(index)
        if index == 1:
            started.set()
            assert release.wait(3)
        if index == 31:
            assert started.wait(3)
            if fail:
                threading.Timer(0.1, release.set).start()
                return httpx.Response(429, text='secret')
            release.set()
        return httpx.Response(200, json={'text': str(index)})

    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    if fail:
        with pytest.raises(multi.ProviderError) as err:
            engine.transcribe(source, 'sf')
        assert 'secret' not in str(err.value) and sorted(calls) == [1, 31]
        assert engine.diagnostics['asr_rate_limit_count'] == 1
    else:
        result = engine.transcribe(source, 'sf', reporter(events))
        assert [s.text for s in result] == ['1', '31', '61', '91', '121']
        assert events == [('start', 121, 5)] + [(i, 5) for i in range(1, 6)]
    assert engine.diagnostics['asr_cloud_requests'] == len(calls)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('encoder_ok', [True, False])
def test_siliconflow_mp3_compression_and_cleanup(tmp_path, monkeypatch, encoder_ok):
    source = recording(tmp_path, 4)  # 128 KB >= 64 KB threshold
    seen = []

    def fake_encode(wav_path, mp3_path, *, bitrate='32k', timeout_seconds=None):
        assert bitrate == '32k'
        if not encoder_ok:
            return None
        mp3_path.write_bytes(b'ID3FAKE-MP3-BYTES')
        return mp3_path

    def handle(r):
        if r.method == 'GET':
            return httpx.Response(200, text=multi.SF_MODEL + ' 免费')
        seen.append(r.content)
        return httpx.Response(200, json={'text': 'ok'})

    monkeypatch.setattr(multi, 'encode_mp3_16k', fake_encode)
    engine = sensevoice(siliconflow_asr_upload_format='mp3', siliconflow_asr_mp3_bitrate='32k')
    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    result = engine.transcribe(source, 'mp3-test')
    assert [s.text for s in result] == ['ok']
    assert len(seen) == 1
    if encoder_ok:
        assert b'audio.mp3' in seen[0] and b'audio/mpeg' in seen[0] and b'ID3FAKE-MP3-BYTES' in seen[0]
    else:
        assert b'audio.wav' in seen[0] and b'RIFF' in seen[0]
    assert list(tmp_path.iterdir()) == [source]


def test_plain_qwen_fallback_rechunks_and_runs_parallel_sensevoice(tmp_path, monkeypatch):
    source = recording(tmp_path, 95)  # >30s so fallback re-chunks 10s -> 35s (3 chunks)
    started = threading.Event()
    release = threading.Event()
    sf_indices = []
    qwen_calls = 0

    def handle(r):
        nonlocal qwen_calls
        if r.method == 'GET':
            return httpx.Response(200, text=multi.SF_MODEL + ' 免费')
        if QWEN_MODEL.encode() in r.content:
            qwen_calls += 1
            return httpx.Response(402, json={'message': 'insufficient balance'})
        idx = r.content[r.content.index(b'data', r.content.index(b'RIFF')) + 8]
        sf_indices.append(idx)
        if idx == 1:
            started.set()
            assert release.wait(3)
        elif idx == 36:
            assert started.wait(3)
            release.set()
        return httpx.Response(200, json={'text': f'chunk-{idx}'})

    engine = PaidQwenTranscriber(qwen(
        qwen_asr_chunk_seconds=10,
        siliconflow_asr_chunk_seconds=35,
        siliconflow_asr_max_workers=2,
        siliconflow_asr_upload_format='wav',
    ))
    monkeypatch.setattr(engine.local, 'transcribe', lambda *a, **kw: pytest.fail('Whisper started'))
    engine._client = lambda: httpx.Client(transport=httpx.MockTransport(handle))
    result = engine.transcribe(source, 'qwen-402-fast')
    assert qwen_calls == 1
    assert sorted(sf_indices) == [1, 36, 71]
    assert [s.text for s in result] == ['chunk-1', 'chunk-36', 'chunk-71']
    assert engine.diagnostics['asr_provider'] == 'siliconflow'
    assert engine.diagnostics['asr_fallback_reason'] == 'cost_policy'
    assert engine.diagnostics['asr_paid_segments'] == 0
    assert engine.diagnostics['asr_fallback_segments'] == 3
    assert list(tmp_path.iterdir()) == [source]


def test_whisper_env_propagates_multi_core_omp_threads(monkeypatch):
    monkeypatch.setattr(multi.os, 'cpu_count', lambda: 8)
    env = multi.UnifiedTranscriber(Settings(asr_provider='faster_whisper', offline_asr_cpu_threads=0))._whisper_env()
    assert env['FASTER_WHISPER_CPU_THREADS'] == '6'
    assert env['OMP_NUM_THREADS'] == '6'
    assert env['MKL_NUM_THREADS'] == '6'
    explicit = multi.UnifiedTranscriber(Settings(asr_provider='faster_whisper', offline_asr_cpu_threads=4))._whisper_env()
    assert explicit['OMP_NUM_THREADS'] == '4' and explicit['FASTER_WHISPER_CPU_THREADS'] == '4'
