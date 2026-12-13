from dataclasses import replace
import json
import time

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.workflow as workflow
from app.config import Settings
from app.errors import WorkflowError
from app.schemas import AnalyzeRequest, AnalysisResult, AnalysisMode, MediaInfo, TranscriptSegment
from app.task_store import SQLiteTaskStore
from app.task_queue import TaskQueue, TaskQueueFull, reconcile_interrupted_tasks


@pytest.fixture
def env(monkeypatch, tmp_path):
    config = replace(Settings(), mock_mode=True, db_path=tmp_path / 'tasks.db',
                     tmp_dir=tmp_path / 'tmp', media_dir=tmp_path / 'media', results_dir=tmp_path / 'results')
    config.ensure_dirs()
    store = SQLiteTaskStore(config.db_path)
    queue = TaskQueue(1, core_workers=1, queue_capacity=2)
    monkeypatch.setattr(main, 'settings', config)
    monkeypatch.setattr(main, 'task_store', store)
    monkeypatch.setattr(main, 'task_queue', queue)
    monkeypatch.setattr(workflow, 'settings', config)
    yield TestClient(main.app), store, config
    queue.shutdown()


def source(store, *, owner='owner', status='succeeded', complete=True):
    task = store.create(AnalyzeRequest(url='https://example.com/video', client_id=owner, use_mock=True))
    result = AnalysisResult(mode=AnalysisMode.summary, transcript='[00:00] 线程池使用有界队列来控制任务数量。',
        segments=[TranscriptSegment(start=0, end=5, text='线程池使用有界队列来控制任务数量。')], output='旧总结',
        media=MediaInfo(source_url='https://example.com/video', audio_path='/private/source.mp4'),
        artifacts={'private': '/private/source.json'}, diagnostics={'asr_model': 'base-int8', 'transcript_complete': complete})
    store.set_partial_result(task.task_id, result)
    if status == 'succeeded': store.set_succeeded(task.task_id, result)
    else: store.set_failed(task.task_id, 'LLM unavailable')
    return task


def submit(client, task_id, *, owner='owner', **options):
    return client.post(f'/tasks/{task_id}/regenerate', headers={'X-Client-Id': owner},
                       json={'mode': 'interview', 'idempotency_key': 'request-one', **options})


def finish(client, task_id):
    for _ in range(100):
        task = client.get(f'/tasks/{task_id}', headers={'X-Client-Id': 'owner'}).json()
        if task['status'] in ('succeeded', 'failed'): return task
        time.sleep(.02)
    pytest.fail('regeneration did not complete')


def test_regenerate_skips_download_and_asr_and_preserves_source(env, monkeypatch):
    client, store, _ = env
    original = source(store)
    def forbidden(*args, **kwargs): raise AssertionError('must not download or transcribe')
    monkeypatch.setattr(workflow, 'select_downloader', forbidden)
    monkeypatch.setattr(workflow, 'select_transcriber', forbidden)
    response = submit(client, original.task_id)
    assert response.status_code == 202
    task = finish(client, response.json()['task_id'])
    assert task['status'] == 'succeeded'
    assert task['result']['mode'] == 'interview'
    assert task['result']['transcript'] == store.get(original.task_id).result.transcript
    assert task['result']['media']['audio_path'] is None
    assert '/private/' not in json.dumps(task['result'])
    assert task['result']['diagnostics']['skipped_stages'] == ['download', 'transcode', 'asr']
    assert store.get(original.task_id).result.output == '旧总结'


@pytest.mark.parametrize('owner', ['other', ''])
def test_regenerate_enforces_source_ownership(env, owner):
    client, store, _ = env
    original = source(store)
    assert submit(client, original.task_id, owner=owner).status_code == 404


def test_regeneration_keeps_the_existing_comment_job(env):
    client, store, _ = env
    original = source(store)
    result = store.get(original.task_id).result
    result.diagnostics.update(comment_job_id="b" * 32, comments_source="captured source")
    store.set_succeeded(original.task_id, result)
    response = submit(client, original.task_id)
    assert response.status_code == 202
    task = finish(client, response.json()["task_id"])
    assert task["result"]["diagnostics"]["comment_job_id"] == "b" * 32
    assert task["result"]["diagnostics"]["comments_source"] == "captured source"
    assert task["request"]["with_comments"] is False


def test_regenerate_is_idempotent_and_rejects_conflicting_options(env):
    client, store, _ = env
    original = source(store)
    first = submit(client, original.task_id)
    assert first.status_code == 202
    same = submit(client, original.task_id)
    assert same.status_code == 202
    assert first.json()['task_id'] == same.json()['task_id']
    assert submit(client, original.task_id, mode='summary').status_code == 409
    assert len(store.list_tasks(client_id='owner')) == 2


@pytest.mark.parametrize('complete,expected', [(True, 202), (False, 422)])
def test_failed_generation_requires_completed_transcript(env, complete, expected):
    client, store, _ = env
    original = source(store, status='failed', complete=complete)
    response = submit(client, original.task_id)
    assert response.status_code == expected
    if expected == 202: assert finish(client, response.json()['task_id'])['status'] == 'succeeded'


def test_queue_full_leaves_no_orphan_and_can_be_retried(env, monkeypatch):
    client, store, _ = env
    original = source(store)
    queue_submit = main.task_queue.submit
    def full(*args, **kwargs): raise TaskQueueFull('busy')
    monkeypatch.setattr(main.task_queue, 'submit', full)
    assert submit(client, original.task_id).status_code == 429
    assert len(store.list_tasks(client_id='owner')) == 1
    monkeypatch.setattr(main.task_queue, 'submit', queue_submit)
    assert submit(client, original.task_id).status_code == 202


def test_queued_snapshot_survives_source_deletion_and_recovery(env, monkeypatch):
    client, store, config = env
    original = source(store)
    queue_submit = main.task_queue.submit
    monkeypatch.setattr(main.task_queue, 'submit', lambda *args, **kwargs: None)
    response = submit(client, original.task_id)
    assert response.status_code == 202
    task_id = response.json()['task_id']
    assert client.delete(f'/tasks/{original.task_id}', headers={'X-Client-Id': 'owner'}).status_code == 204
    monkeypatch.setattr(main.task_queue, 'submit', queue_submit)
    pending = reconcile_interrupted_tasks(store, config).pending
    assert [item.task_id for item in pending] == [task_id]
    main._resume_task(pending[0])
    assert finish(client, task_id)['status'] == 'succeeded'


def test_private_llm_key_is_not_persisted_and_missing_key_fails_recovery(env, monkeypatch):
    client, store, config = env
    original = source(store)
    queue_submit = main.task_queue.submit
    monkeypatch.setattr(main.task_queue, 'submit', lambda *args, **kwargs: None)
    response = submit(client, original.task_id, llm_api_key='synthetic-private-key', llm_base_url='https://example.org/v1')
    assert response.status_code == 202
    task_id = response.json()['task_id']
    store.delete(original.task_id)
    for path in config.db_path.parent.rglob('*'):
        if path.is_file(): assert b'synthetic-private-key' not in path.read_bytes()
    monkeypatch.setattr(main.task_queue, 'submit', queue_submit)
    main._resume_task(reconcile_interrupted_tasks(store, config).pending[0])
    task = finish(client, task_id)
    assert task['status'] == 'failed'
    assert '凭据' in task['error']
    assert task['result'] and task['result']['diagnostics']['transcript_complete'] is True
    retried=submit(client,task_id,idempotency_key='new-credential-retry',llm_api_key='replacement-private-key')
    assert retried.status_code==202
    assert finish(client,retried.json()['task_id'])['status']=='succeeded'


def test_actual_llm_failure_preserves_complete_transcript_for_regeneration(env, monkeypatch):
    client, store, _ = env
    generate = workflow._generate_output
    monkeypatch.setattr(workflow, '_generate_output', lambda *args, **kwargs: (_ for _ in ()).throw(WorkflowError('injected LLM failure')))
    response = client.post('/analyze', headers={'X-Client-Id':'owner'},
                           json={'url':'https://example.com/video','use_mock':True,'with_comments':False})
    assert response.status_code == 202
    failed = finish(client, response.json()['task_id'])
    assert failed['status'] == 'failed'
    assert failed['result']['diagnostics']['transcript_complete'] is True
    monkeypatch.setattr(workflow, '_generate_output', generate)
    regenerated = submit(client, failed['task_id'])
    assert regenerated.status_code == 202
    assert finish(client, regenerated.json()['task_id'])['status'] == 'succeeded'


def test_deleting_regenerated_task_removes_private_snapshot(env):
    import sqlite3
    client, store, config = env
    response = submit(client, source(store).task_id)
    assert response.status_code == 202
    task_id = response.json()['task_id']
    assert finish(client, task_id)['status'] == 'succeeded'
    # Cover automatic retention/task-store deletion as well as HTTP deletion.
    store.delete(task_id)
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM regenerations WHERE task_id=?',(task_id,)).fetchone()[0] == 0


def test_concurrent_identical_requests_create_one_generation(env):
    from concurrent.futures import ThreadPoolExecutor
    client, store, _ = env
    original = source(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: submit(client, original.task_id), range(4)))
    assert [r.status_code for r in replies] == [202]*4
    assert len({r.json()['task_id'] for r in replies}) == 1


def test_retry_adopts_legacy_generation_after_only_source_was_adopted(env):
    from fastapi import HTTPException
    from app.regeneration import RegenerateRequest, RegenerationStore

    _, store, config = env
    original = source(store)
    snapshots = RegenerationStore(config)
    options = RegenerateRequest(idempotency_key='legacy-retry')
    generated_id, _ = snapshots.create(original.task_id, 'owner', options)
    # A link submission retry can adopt the source before /auth/me adopts history.
    new_owner = 'account:admin:fixture'
    store.adopt_browser_tasks('owner', new_owner, task_id=original.task_id)

    with pytest.raises(HTTPException) as error:
        snapshots.create(original.task_id, new_owner, options.model_copy(update={'mode': AnalysisMode.interview}))
    assert error.value.status_code == 409
    assert store.get(generated_id).owner_id == 'owner'

    retried_id, request = snapshots.create(original.task_id, new_owner, options)

    assert retried_id == generated_id and request is None
    assert store.get(generated_id).owner_id == new_owner
    assert store.get(generated_id).request.client_id == 'owner'
    assert len(store.list_tasks(client_id=new_owner)) == 2


@pytest.mark.parametrize('prior_owner', ['another-browser', 'account:' + 'a' * 32])
def test_retry_never_returns_a_generation_owned_by_someone_else(env, prior_owner):
    from fastapi import HTTPException
    from app.regeneration import RegenerateRequest, RegenerationStore

    _, store, config = env
    original = source(store)
    snapshots = RegenerationStore(config)
    options = RegenerateRequest(idempotency_key='separate-owner')
    generated_id, _ = snapshots.create(original.task_id, 'owner', options)
    store.adopt_browser_tasks('owner', prior_owner, task_id=generated_id)

    with pytest.raises(HTTPException) as error:
        snapshots.create(original.task_id, 'owner', options)

    assert error.value.status_code == 404
    assert store.get(generated_id).owner_id == prior_owner
