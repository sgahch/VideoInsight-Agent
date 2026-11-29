from dataclasses import replace
import json

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.config import Settings
from app.schemas import AnalyzeRequest
from app.task_store import SQLiteTaskStore
from app.streaming import iter_events
from test_retrieval import long_result, result


@pytest.fixture
def evidence_env(monkeypatch, tmp_path):
    config = replace(Settings(), db_path=tmp_path/'tasks.db', tmp_dir=tmp_path/'tmp',
                     results_dir=tmp_path/'results', media_dir=tmp_path/'media')
    config.ensure_dirs()
    store=SQLiteTaskStore(config.db_path)
    monkeypatch.setattr(main,'settings',config)
    monkeypatch.setattr(main,'task_store',store)
    task=store.create(AnalyzeRequest(url='https://example.com/video',client_id='owner',use_mock=True))
    store.set_succeeded(task.task_id,long_result())
    return TestClient(main.app),store,task.task_id,config


def test_opt_in_retrieval_returns_sources_and_only_sends_bounded_context(evidence_env,monkeypatch):
    client,store,task_id,config=evidence_env
    received=[]
    def answer(self,question,transcript,metadata=None,history=None):
        received.append(transcript)
        return '根据视频证据 [S9999]'
    monkeypatch.setattr(main.MockLlmAnalyzer,'chat',answer)
    response=client.post(f'/tasks/{task_id}/chat',headers={'X-Client-Id':'owner'},
                         json={'question':'断点续传的分片哈希有什么作用？','retrieval':True})
    assert response.status_code==200
    data=response.json()
    assert data['sources'] and all(s['task_id']==task_id for s in data['sources'])
    assert len(received[0]) < len(store.get(task_id).result.transcript)
    assert data['diagnostics']['invalid_citation_ids']==['S9999']
    assert data['diagnostics']['usage'] is None


def test_retrieval_stream_sends_sources_before_deltas_and_diagnostics_at_end(evidence_env):
    client,store,task_id,config=evidence_env
    response=client.post(f'/tasks/{task_id}/chat/stream',headers={'X-Client-Id':'owner'},
                         json={'question':'断点续传','retrieval':True})
    events=[(event,json.loads(data)) for event,data in iter_events(response.iter_lines())]
    assert events[0][0]=='sources'
    assert events[0][1]['sources']
    assert events[-1][0]=='done' and 'diagnostics' in events[-1][1]
    assert any(event=='delta' for event,_ in events)


def test_retrieval_no_evidence_returns_explanation_without_llm_call(evidence_env,monkeypatch):
    client,store,task_id,config=evidence_env
    def forbidden(*args,**kwargs): raise AssertionError('no evidence must not incur inference')
    monkeypatch.setattr(main.MockLlmAnalyzer,'chat',forbidden)
    response=client.post(f'/tasks/{task_id}/chat',headers={'X-Client-Id':'owner'},
                         json={'question':'火星殖民基地燃料需求','retrieval':True})
    assert response.status_code==200
    assert '证据' in response.json()['answer']
    assert response.json()['sources']==[]


def test_retrieval_is_owned_and_delete_removes_index(evidence_env):
    client,store,task_id,config=evidence_env
    url=f'/tasks/{task_id}/chat'
    assert client.post(url,headers={'X-Client-Id':'other'},json={'question':'断点续传','retrieval':True}).status_code==404
    folder=config.db_path.parent/'retrieval-index'
    assert not folder.exists()
    assert client.post(url,headers={'X-Client-Id':'owner'},json={'question':'断点续传','retrieval':True}).status_code==200
    assert list(folder.glob('*.json'))
    assert client.delete(f'/tasks/{task_id}',headers={'X-Client-Id':'owner'}).status_code==204
    assert list(folder.glob('*.json'))==[]


def test_retrieval_long_question_fails_validation_before_inference(evidence_env):
    client,store,task_id,config=evidence_env
    response=client.post(f'/tasks/{task_id}/chat',headers={'X-Client-Id':'owner'},
                         json={'question':'超长问题'*5000,'retrieval':True})
    assert response.status_code==422


def test_focus_validates_ownership_version_and_combination_before_model(evidence_env,monkeypatch):
    client,store,task_id,config=evidence_env
    model_calls=[]
    def answer(self,*args,**kwargs):
        model_calls.append(1)
        return '根据视频证据 [S1]'
    monkeypatch.setattr(main.MockLlmAnalyzer,'chat',answer)
    from app.document import build_document
    doc=build_document(task_id,store.get(task_id).result)
    ids=[b.id for b in doc.blocks[:4]]
    url=f'/tasks/{task_id}/chat'
    base={'question':'这几段说了什么？','retrieval':True,
          'focus':{'document_version':doc.document_version,'block_ids':ids}}
    assert client.post(url,headers={'X-Client-Id':'other'},json=base).status_code==404
    assert client.post(url,headers={'X-Client-Id':'owner'},json={**base,'retrieval':False}).status_code==422
    stale=client.post(url,headers={'X-Client-Id':'owner'},json={**base,'focus':{**base['focus'],'document_version':'stale'}})
    assert stale.status_code==409
    invalid=client.post(url,headers={'X-Client-Id':'owner'},json={**base,'focus':{'document_version':doc.document_version,'block_ids':['S9999']}})
    assert invalid.status_code==422
    assert model_calls==[]
    accepted=client.post(url,headers={'X-Client-Id':'owner'},json=base)
    assert accepted.status_code==200
    assert model_calls
    assert accepted.json()['diagnostics']['input_chars'] <= 12000
    assert set(ids) <= {s['id'] for s in accepted.json()['sources']}


def test_focus_stream_sends_focused_sources_before_deltas(evidence_env):
    client,store,task_id,config=evidence_env
    from app.document import build_document
    doc=build_document(task_id,store.get(task_id).result)
    ids=[doc.blocks[0].id]
    response=client.post(f'/tasks/{task_id}/chat/stream',headers={'X-Client-Id':'owner'},
                         json={'question':'这段讲了什么？','retrieval':True,
                               'focus':{'document_version':doc.document_version,'block_ids':ids}})
    events=[(event,json.loads(data)) for event,data in iter_events(response.iter_lines())]
    assert events[0][0]=='sources'
    assert {s['id'] for s in events[0][1]['sources']} >= set(ids)
    assert any(event=='delta' for event,_ in events)
    assert events[-1][0]=='done'
