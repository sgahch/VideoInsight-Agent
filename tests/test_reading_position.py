from dataclasses import replace
from types import SimpleNamespace
import sqlite3
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from test_retrieval import result


@pytest.fixture
def position_env(monkeypatch, tmp_path):
    import app.main as main
    from app.config import Settings
    from app.task_store import SQLiteTaskStore
    from app.schemas import AnalyzeRequest
    config = replace(Settings(), db_path=tmp_path/'tasks.db', tmp_dir=tmp_path/'tmp',
                     results_dir=tmp_path/'results', media_dir=tmp_path/'media',
                     auth_token=None, auth_password_hash=None, mock_mode=True)
    config.ensure_dirs()
    store = SQLiteTaskStore(config.db_path)
    monkeypatch.setattr(main, 'settings', config)
    monkeypatch.setattr(main, 'task_store', store)
    def make_task(owner='a', data=None):
        task = store.create(AnalyzeRequest(url='https://example.com/reading', client_id=owner,
                                           use_mock=True, with_comments=False))
        store.set_succeeded(task.task_id, data if data is not None
                            else result('位置验证文稿内容。', '第二段位置验证。'))
        return task.task_id
    env = SimpleNamespace(client=TestClient(main.app), store=store, config=config,
                          make_task=make_task, monkeypatch=monkeypatch)
    return env


def _put_position(env, task, owner='a', **overrides):
    doc = env.client.get(f'/tasks/{task}/document', headers={'X-Client-Id': owner}).json()
    body = {'document_version': doc['document_version'], 'block_id': doc['blocks'][0]['id'],
            'seconds': 3.5, 'tab': 'transcript', **overrides}
    return env.client.put(f'/tasks/{task}/reading-position', headers={'X-Client-Id': owner}, json=body)


def test_position_roundtrip_survives_store_rebuild_and_other_session(position_env):
    env = position_env
    task = env.make_task()
    assert _put_position(env, task).status_code == 200
    fetched = env.client.get(f'/tasks/{task}/reading-position', headers={'X-Client-Id': 'a'})
    assert fetched.status_code == 200
    assert fetched.json()['seconds'] == 3.5
    # 重建 store 后可读
    from app.task_store import SQLiteTaskStore
    env.store = SQLiteTaskStore(env.config.db_path)
    import app.main as main
    env.monkeypatch.setattr(main, 'task_store', env.store)
    assert env.client.get(f'/tasks/{task}/reading-position', headers={'X-Client-Id': 'a'}).status_code == 200


def test_position_validation_and_ownership(position_env):
    env = position_env
    task = env.make_task()
    headers = {'X-Client-Id': 'a'}
    url = f'/tasks/{task}/reading-position'
    assert env.client.get(url, headers=headers).status_code == 204
    assert env.client.get(url, headers={'X-Client-Id': 'b'}).status_code == 404
    doc = env.client.get(f'/tasks/{task}/document', headers=headers).json()
    base = {'document_version': doc['document_version'], 'block_id': doc['blocks'][0]['id'],
            'seconds': 1, 'tab': 'transcript'}
    assert env.client.put(url, headers={'X-Client-Id': 'b'}, json=base).status_code == 404
    assert env.client.put(url, headers=headers, json={**base, 'document_version': 'stale'}).status_code == 409
    assert env.client.put(url, headers=headers, json={**base, 'block_id': 'S9999'}).status_code == 422
    assert env.client.put(url, headers=headers, json={**base, 'seconds': -1}).status_code == 422
    assert env.client.put(url, headers=headers, json={**base, 'tab': 'chat'}).status_code == 422
    # NaN 不是合法 JSON，客户端根本发不出；store 层直接拒绝作为纵深防御
    from app.reading_store import ReadingPositionStore, ReadingValidationError
    positions = ReadingPositionStore(env.config.db_path)
    with pytest.raises(ReadingValidationError):
        positions.put(task, 'a', doc['document_version'], doc['blocks'][0]['id'], float('nan'), 'transcript')
    ok = env.client.put(url, headers=headers, json={**base, 'seconds': None})
    assert ok.status_code == 200
    assert ok.json()['seconds'] is None


def test_untimed_block_stores_no_fake_seconds(position_env):
    env = position_env
    data = result('没有时间戳的文稿。', timestamps=False)
    task = env.make_task(data=data)
    doc = env.client.get(f'/tasks/{task}/document', headers={'X-Client-Id': 'a'}).json()
    assert doc['blocks'][0]['start'] is None
    response = env.client.put(f'/tasks/{task}/reading-position', headers={'X-Client-Id': 'a'},
                              json={'document_version': doc['document_version'],
                                    'block_id': doc['blocks'][0]['id'], 'seconds': 42, 'tab': 'transcript'})
    assert response.status_code == 200
    assert response.json()['seconds'] is None


def test_position_cascades_on_api_delete_and_retention_cleanup(position_env):
    env = position_env
    first = env.make_task()
    second = env.make_task()
    assert _put_position(env, first).status_code == 200
    assert _put_position(env, second).status_code == 200
    assert env.client.delete(f'/tasks/{first}', headers={'X-Client-Id': 'a'}).status_code == 204
    assert env.client.get(f'/tasks/{first}/reading-position', headers={'X-Client-Id': 'a'}).status_code == 404
    assert env.client.get(f'/tasks/{second}/reading-position', headers={'X-Client-Id': 'a'}).status_code == 200
    # 保留期清理也要清位置
    stamp = (datetime.now() - timedelta(hours=48)).isoformat(timespec='seconds')
    with sqlite3.connect(env.config.db_path) as conn:
        conn.execute('UPDATE tasks SET created_at = ?, updated_at = ? WHERE task_id = ?',
                     (stamp, stamp, second))
    from app.cleanup import run_cleanup
    run_cleanup(env.store, env.config, retention_hours=24)
    assert env.client.get(f'/tasks/{second}/reading-position', headers={'X-Client-Id': 'a'}).status_code == 404


def test_get_position_does_not_touch_result_or_used_at(position_env):
    env = position_env
    task = env.make_task()
    assert _put_position(env, task).status_code == 200
    before = env.store.get(task).model_dump(mode='json')
    assert env.client.get(f'/tasks/{task}/reading-position', headers={'X-Client-Id': 'a'}).status_code == 200
    after = env.store.get(task).model_dump(mode='json')
    assert before == after


def test_corrupt_legacy_task_result_is_rejected_not_crashed(position_env):
    """旧库或损坏的 result_json 让 PUT 返回 422，而不是 500。"""
    import sqlite3
    env = position_env
    task = env.make_task()
    with sqlite3.connect(env.config.db_path) as conn:
        conn.execute("UPDATE tasks SET result_json = 'not-json' WHERE task_id = ?", (task,))
    response = env.client.put(f'/tasks/{task}/reading-position', headers={'X-Client-Id': 'a'},
                              json={'document_version': 'v1', 'block_id': 'S1',
                                    'seconds': 1, 'tab': 'transcript'})
    assert response.status_code == 422
