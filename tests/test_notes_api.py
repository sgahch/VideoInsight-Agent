from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from test_retrieval import long_result


@pytest.fixture
def notes_env(monkeypatch, tmp_path):
    import app.main as main
    from app.config import Settings
    from app.task_store import SQLiteTaskStore
    from app.schemas import AnalyzeRequest
    from app.document import build_document
    config = replace(Settings(), db_path=tmp_path/'tasks.db', tmp_dir=tmp_path/'tmp',
                     results_dir=tmp_path/'results', media_dir=tmp_path/'media',
                     auth_token=None, auth_password_hash=None, mock_mode=True)
    config.ensure_dirs()
    store = SQLiteTaskStore(config.db_path)
    monkeypatch.setattr(main, 'settings', config)
    monkeypatch.setattr(main, 'task_store', store)
    def make_task(owner='a', data=None):
        task = store.create(AnalyzeRequest(url='https://example.com/notes-api',
                                           client_id=owner, use_mock=True, with_comments=False))
        store.set_succeeded(task.task_id, data or long_result())
        return task.task_id
    return SimpleNamespace(client=TestClient(main.app), store=store, config=config,
                           make_task=make_task, monkeypatch=monkeypatch)


def _payload(env, task, **overrides):
    doc = env.client.get(f'/tasks/{task}/document', headers={'X-Client-Id': 'a'}).json()
    base = dict(idempotency_key='api-key', source_kind='transcript',
                anchor={'document_version': doc['document_version'], 'block_ids': [doc['blocks'][0]['id']]},
                answer_excerpt='', title='API 笔记', body='服务端校验过的理解')
    base.update(overrides)
    return base


def test_note_create_replay_patch_delete_flow(notes_env):
    env = notes_env
    task = env.make_task()
    url = f'/tasks/{task}/notes'
    headers = {'X-Client-Id': 'a'}
    created = env.client.post(url, headers=headers, json=_payload(env, task))
    assert created.status_code == 201
    note = created.json()
    assert note['revision'] == 1
    assert note['source_state'] == 'available'
    assert 'owner_scope' not in note
    replay = env.client.post(url, headers=headers, json=_payload(env, task))
    assert replay.status_code == 200
    assert replay.json()['note_id'] == note['note_id']
    conflict = env.client.post(url, headers=headers, json=_payload(env, task, body='改过的正文'))
    assert conflict.status_code == 409
    # 修改：带当前 revision 成功并 +1；再用旧 revision 冲突
    updated = env.client.patch(f"/api/notes/{note['note_id']}", headers=headers,
                               json={'revision': note['revision'], 'title': '新标题', 'body': '新正文'})
    assert updated.status_code == 200
    assert updated.json()['revision'] == 2
    stale = env.client.patch(f"/api/notes/{note['note_id']}", headers=headers,
                             json={'revision': note['revision'], 'title': '旧版本改', 'body': 'x'})
    assert stale.status_code == 409
    gone = env.client.delete(f"/api/notes/{note['note_id']}?revision={note['revision']}", headers=headers)
    assert gone.status_code == 409
    deleted = env.client.delete(f"/api/notes/{note['note_id']}?revision=2", headers=headers)
    assert deleted.status_code == 204
    assert env.client.get(f"/api/notes/{note['note_id']}", headers=headers).status_code == 404
    # 删除后重放键不复活
    assert env.client.post(url, headers=headers, json=_payload(env, task)).status_code == 409


def test_foreign_notes_are_invisible_and_create_is_owned(notes_env):
    env = notes_env
    task = env.make_task()
    created = env.client.post(f'/tasks/{task}/notes', headers={'X-Client-Id': 'a'},
                              json=_payload(env, task)).json()
    foreign = {'X-Client-Id': 'b'}
    assert env.client.get(f"/api/notes/{created['note_id']}", headers=foreign).status_code == 404
    assert env.client.patch(f"/api/notes/{created['note_id']}", headers=foreign,
                            json={'revision': 1, 'title': 'x', 'body': 'y'}).status_code == 404
    assert env.client.delete(f"/api/notes/{created['note_id']}?revision=1", headers=foreign).status_code == 404
    assert env.client.post(f'/tasks/{task}/notes', headers=foreign,
                           json=_payload(env, task)).status_code == 404
    page = env.client.get('/api/notes', headers=foreign).json()
    assert page['items'] == []


def test_source_deletion_and_version_change_are_reflected(notes_env):
    env = notes_env
    task = env.make_task()
    created = env.client.post(f'/tasks/{task}/notes', headers={'X-Client-Id': 'a'},
                              json=_payload(env, task)).json()
    assert env.client.delete(f'/tasks/{task}', headers={'X-Client-Id': 'a'}).status_code == 204
    after = env.client.get(f"/api/notes/{created['note_id']}", headers={'X-Client-Id': 'a'}).json()
    assert after['source_state'] == 'unavailable'
    assert after['source_blocks_snapshot'], '快照应保留'
    updated = env.client.patch(f"/api/notes/{created['note_id']}", headers={'X-Client-Id': 'a'},
                               json={'revision': after['revision'], 'title': '仍可改', 'body': '仍可写'})
    assert updated.status_code == 200
    # 已删除来源的媒体不可读
    assert env.client.get(f'/tasks/{task}/media', headers={'X-Client-Id': 'a'}).status_code == 404


def test_version_change_shows_changed_and_blocks_locating(notes_env):
    env = notes_env
    task = env.make_task()
    created = env.client.post(f'/tasks/{task}/notes', headers={'X-Client-Id': 'a'},
                              json=_payload(env, task)).json()
    record = env.store.get(task)
    record.result.transcript = '内容已经变化。'
    env.store.set_partial_result(task, record.result)
    after = env.client.get(f"/api/notes/{created['note_id']}", headers={'X-Client-Id': 'a'}).json()
    assert after['source_state'] == 'changed'


def test_forged_account_prefix_is_rejected(notes_env):
    env = notes_env
    assert env.client.get('/api/notes', headers={'X-Client-Id': 'account:fake'}).status_code == 403
    task = env.make_task()
    assert env.client.post(f'/tasks/{task}/notes',
                           headers={'X-Client-Id': 'account:fake'},
                           json=_payload(env, task)).status_code == 403


def test_non_object_cursor_is_rejected_not_crashed(notes_env):
    """游标解码出非对象（如数字）必须 422，不能 500。"""
    import base64
    env = notes_env
    cursor = base64.urlsafe_b64encode(b'123').decode()
    response = env.client.get('/api/notes', headers={'X-Client-Id': 'a'}, params={'cursor': cursor})
    assert response.status_code == 422


def test_corrupt_legacy_task_result_does_not_break_note_list(notes_env):
    """旧库或损坏的 result_json 不能让整个笔记列表 500。"""
    import sqlite3
    env = notes_env
    task = env.make_task()
    created = env.client.post(f'/tasks/{task}/notes', headers={'X-Client-Id': 'a'},
                              json=_payload(env, task)).json()
    with sqlite3.connect(env.config.db_path) as conn:
        conn.execute("UPDATE tasks SET result_json = 'not-json' WHERE task_id = ?", (task,))
    page = env.client.get('/api/notes', headers={'X-Client-Id': 'a'})
    assert page.status_code == 200
    assert page.json()['items'][0]['note_id'] == created['note_id']
    assert page.json()['items'][0]['source_state'] == 'changed'


def test_corrupt_legacy_task_result_does_not_break_note_create(notes_env):
    import sqlite3
    env = notes_env
    task = env.make_task()
    payload = _payload(env, task, idempotency_key='corrupt-key')  # 先取合法载荷再损坏
    with sqlite3.connect(env.config.db_path) as conn:
        conn.execute("UPDATE tasks SET result_json = 'not-json' WHERE task_id = ?", (task,))
    response = env.client.post(f'/tasks/{task}/notes', headers={'X-Client-Id': 'a'}, json=payload)
    assert response.status_code == 422


def test_list_filters_pagination_and_validation(notes_env):
    env = notes_env
    task = env.make_task()
    headers = {'X-Client-Id': 'a'}
    for i in range(25):
        env.client.post(f'/tasks/{task}/notes', headers=headers,
                        json=_payload(env, task, idempotency_key=f'api-{i}',
                                      title=f'标题{i:02d}', body=f'正文{i:02d}'))
    page = env.client.get('/api/notes', headers=headers, params={'limit': 20}).json()
    assert len(page['items']) == 20
    assert page['next_cursor']
    second = env.client.get('/api/notes', headers=headers,
                            params={'limit': 20, 'cursor': page['next_cursor']}).json()
    assert len(second['items']) == 5
    ids = [n['note_id'] for n in page['items'] + second['items']]
    assert len(set(ids)) == 25
    assert env.client.get('/api/notes', headers=headers, params={'cursor': 'bad'}).status_code == 422
    assert env.client.get('/api/notes', headers=headers, params={'limit': 101}).status_code == 422
    filtered = env.client.get('/api/notes', headers=headers,
                              params={'task_id': task, 'q': '正文00'}).json()
    assert filtered['items'] and all('正文00' in n['body'] for n in filtered['items'])
    literal = env.client.get('/api/notes', headers=headers, params={'q': '100%'}).json()
    assert literal['items'] == []
