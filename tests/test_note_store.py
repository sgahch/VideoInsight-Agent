import sqlite3
import threading
from dataclasses import replace

import pytest

from app.config import Settings
from app.task_store import SQLiteTaskStore
from app.schemas import AnalyzeRequest
from test_retrieval import long_result


@pytest.fixture
def note_env(tmp_path):
    from app.note_store import NoteStore
    from app.note_schemas import NoteCreate, DocumentAnchor
    from app.document import build_document
    config = replace(Settings(), db_path=tmp_path/'tasks.db', tmp_dir=tmp_path/'tmp',
                     results_dir=tmp_path/'results', media_dir=tmp_path/'media',
                     auth_token=None, auth_password_hash=None, mock_mode=True)
    config.ensure_dirs()
    store = SQLiteTaskStore(config.db_path)
    notes = NoteStore(config.db_path)
    docs = {}

    def make_task(owner='a'):
        task = store.create(AnalyzeRequest(url='https://example.com/notes', client_id=owner,
                                           use_mock=True, with_comments=False))
        data = long_result()
        store.set_succeeded(task.task_id, data)
        docs[owner] = build_document(task.task_id, data)
        return task.task_id

    default_task = make_task('a')

    def create_note(task_id=None, owner='a', **overrides):
        doc = docs[owner]
        base = dict(idempotency_key='key-1', source_kind='transcript',
                    anchor=DocumentAnchor(document_version=doc.document_version,
                                          block_ids=[doc.blocks[0].id]),
                    answer_excerpt='', title='标题', body='我的理解')
        base.update(overrides)
        return notes.create(task_id or default_task, owner, NoteCreate(**base))
    return Simple(notes=notes, store=store, task_id=default_task, doc=docs['a'],
                  create_note=create_note, make_task=make_task)


class Simple:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_create_returns_first_flag_and_replay_returns_same_note(note_env):
    note, created = note_env.create_note()
    assert created is True
    assert note.revision == 1
    assert note.source_blocks_snapshot and note.source_blocks_snapshot[0].text
    replay, created_again = note_env.create_note()
    assert created_again is False
    assert replay.note_id == note.note_id


def test_same_key_different_content_conflicts(note_env):
    from app.note_store import NoteConflict
    note_env.create_note()
    with pytest.raises(NoteConflict):
        note_env.create_note(body='另一份正文')


def test_concurrent_same_key_creates_exactly_one_note(note_env):
    from app.note_store import NoteStore
    from app.note_schemas import NoteCreate, DocumentAnchor
    doc = note_env.doc
    barrier = threading.Barrier(2)
    results = []
    def create():
        local = NoteStore(note_env.notes.db_path)
        barrier.wait()
        try:
            note, created = local.create(note_env.task_id, 'a', NoteCreate(
                idempotency_key='concurrent-key', source_kind='transcript',
                anchor=DocumentAnchor(document_version=doc.document_version,
                                      block_ids=[doc.blocks[0].id]),
                answer_excerpt='', title='并发', body='同时创建'))
            results.append((note.note_id, created, None))
        except Exception as exc:  # noqa: BLE001
            results.append((None, None, type(exc).__name__))
    threads = [threading.Thread(target=create) for _ in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    created = [(note_id, first) for note_id, first, error in results if error is None]
    assert len(created) == 2  # 一次 201、一次幂等 200
    assert sum(1 for _, first in created if first) == 1
    assert len({note_id for note_id, _ in created}) == 1
    with sqlite3.connect(note_env.notes.db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    assert count == 1


def test_create_and_task_delete_concurrency_is_atomic(note_env):
    from app.note_store import NoteStore, NoteConflict
    from app.note_schemas import NoteCreate, DocumentAnchor
    doc = note_env.doc
    barrier = threading.Barrier(2)
    outcomes = []
    def creator():
        local = NoteStore(note_env.notes.db_path)
        barrier.wait()
        try:
            note, created = local.create(note_env.task_id, 'a', NoteCreate(
                idempotency_key='race-key', source_kind='transcript',
                anchor=DocumentAnchor(document_version=doc.document_version,
                                      block_ids=[doc.blocks[0].id]),
                answer_excerpt='', title='竞态', body='并发删除'))
            outcomes.append(('created', note.note_id))
        except Exception as exc:  # noqa: BLE001
            outcomes.append((type(exc).__name__, None))
    def deleter():
        barrier.wait()
        note_env.store.delete(note_env.task_id)
    threads = [threading.Thread(target=creator), threading.Thread(target=deleter)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    kind = outcomes[0][0]
    assert kind in ('created', 'ReadingTaskNotFound', 'NoteValidationError')
    if kind == 'created':
        # 先保存成功：快照独立，之后读改导出仍可用
        note = note_env.notes.get(outcomes[0][1], 'a')
        assert note.source_blocks_snapshot
        assert note_env.notes.update(note.note_id, 'a', note.revision, '新标题', '新正文').revision == 2


def test_replay_after_note_deleted_does_not_resurrect(note_env):
    from app.note_store import NoteConflict
    note, _ = note_env.create_note()
    note_env.notes.delete(note.note_id, 'a', note.revision)
    with pytest.raises(NoteConflict):
        note_env.create_note()


def test_replay_after_source_deleted_returns_original_note(note_env):
    note, _ = note_env.create_note()
    note_env.store.delete(note_env.task_id)
    replay, created = note_env.create_note()
    assert created is False
    assert replay.note_id == note.note_id
    assert replay.source_blocks_snapshot == note.source_blocks_snapshot


def test_revision_conflict_between_two_connections(note_env):
    from app.note_store import NoteConflict
    from app.note_store import NoteStore
    note, _ = note_env.create_note()
    first = NoteStore(note_env.notes.db_path).update(note.note_id, 'a', note.revision, 'A', 'B')
    assert first.revision == 2
    with pytest.raises(NoteConflict):
        NoteStore(note_env.notes.db_path).update(note.note_id, 'a', note.revision, 'C', 'D')


def test_foreign_access_is_invisible(note_env):
    from app.note_store import NoteNotFound
    note, _ = note_env.create_note()
    task_b = note_env.make_task(owner='b')
    other, _ = note_env.create_note(task_id=task_b, owner='b', idempotency_key='key-b')
    with pytest.raises(NoteNotFound):
        note_env.notes.get(note.note_id, 'b')
    with pytest.raises(NoteNotFound):
        note_env.notes.update(note.note_id, 'b', note.revision, 'x', 'y')
    with pytest.raises(NoteNotFound):
        note_env.notes.delete(note.note_id, 'b', note.revision)
    assert note_env.notes.list('b').items == [other]


def test_bounds_reject_oversize_and_accept_exact(note_env):
    from pydantic import ValidationError
    from app.note_schemas import NoteCreate, DocumentAnchor
    from app.note_store import NoteValidationError
    doc = note_env.doc
    anchor = DocumentAnchor(document_version=doc.document_version, block_ids=[doc.blocks[0].id])
    exact = NoteCreate(idempotency_key='exact', source_kind='transcript', anchor=anchor,
                       answer_excerpt='', title='标'*200, body='正'*8000)
    assert note_env.notes.create(note_env.task_id, 'a', exact)[0].title == '标'*200
    for key, value in [('title', '超'*201), ('body', '超'*8001), ('answer_excerpt', '摘'*8001),
                       ('idempotency_key', 'k'*129), ('idempotency_key', '')]:
        base = dict(idempotency_key='bounds-key', source_kind='transcript', anchor=anchor,
                    answer_excerpt='', title='t', body='b')
        base[key] = value
        with pytest.raises(ValidationError):
            NoteCreate(**base)


def test_transcript_kind_requires_anchor_and_answer_may_omit_it(note_env):
    from app.note_schemas import NoteCreate, DocumentAnchor
    from app.note_store import NoteValidationError
    with pytest.raises(NoteValidationError):
        note_env.notes.create(note_env.task_id, 'a', NoteCreate(
            idempotency_key='no-anchor', source_kind='transcript', anchor=None,
            answer_excerpt='', title='t', body='b'))
    note, _ = note_env.notes.create(note_env.task_id, 'a', NoteCreate(
        idempotency_key='answer-no-anchor', source_kind='answer', anchor=None,
        answer_excerpt='AI 回答摘录', title='t', body='b'))
    assert note.source_blocks_snapshot == []
    assert note.answer_excerpt == 'AI 回答摘录'


def test_list_keyset_pagination_and_literal_search(note_env):
    from app.note_schemas import NoteCreate, DocumentAnchor
    from app.note_store import NoteValidationError
    doc = note_env.doc
    anchor = DocumentAnchor(document_version=doc.document_version, block_ids=[doc.blocks[0].id])
    for i in range(25):
        note_env.notes.create(note_env.task_id, 'a', NoteCreate(
            idempotency_key=f'page-{i}', source_kind='transcript', anchor=anchor,
            answer_excerpt='', title=f'标题{i:02d}', body=f'正文{i:02d} 含百分比 100%'))
    page = note_env.notes.list('a', limit=20)
    assert len(page.items) == 20
    assert page.next_cursor
    second = note_env.notes.list('a', limit=20, cursor=page.next_cursor)
    assert len(second.items) == 5
    ids = [n.note_id for n in page.items + second.items]
    assert len(set(ids)) == 25
    with pytest.raises(NoteValidationError):
        note_env.notes.list('a', cursor='garbage')
    # % 和 _ 是字面字符，不是通配符
    assert note_env.notes.list('a', q='100%').items
    assert note_env.notes.list('a', q='100_').items == []
