import json
import sqlite3
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

import app.account_auth as accounts
import app.main as main
import app.security as security
from app.config import Settings
from app.llm_settings import LlmSettingsStore
from app.schemas import AnalyzeRequest, AnalysisMode

KEY = 'synthetic-account-model-key'
PROFILE = {'provider':'custom','base_url':'https://models.example/v1','model':'actual-model-id','protocol':'chat_completions','api_key':KEY}


def test_groq_default_is_publicly_configured_without_exposing_its_key(tmp_path):
    config = Settings(db_path=tmp_path / "tasks.db", llm_provider="groq",
                      llm_base_url="https://api.groq.com/openai/v1", llm_model="qwen/qwen3.8-27b",
                      groq_api_key=KEY, openai_api_key=None, deepseek_api_key=None)
    profile = LlmSettingsStore(config).public(None)
    assert profile["configured"] is True
    assert profile["source"] == "server"
    assert KEY not in str(profile)


def test_account_can_use_server_model_and_restore_saved_profile(env, monkeypatch):
    cfg, ((alice, _), (bob, _)) = env
    cfg = replace(cfg, llm_provider="groq", llm_base_url="https://api.groq.com/openai/v1",
                  llm_model="server-model", groq_api_key="synthetic-groq-key")
    monkeypatch.setattr(main, "settings", cfg)
    assert alice.put("/llm/settings", json=PROFILE).status_code == 200
    assert bob.put("/llm/settings", json=PROFILE).status_code == 200

    default = alice.put("/llm/source", json={"source": "server"}).json()
    assert default["source"] == "server" and default["account_profile_saved"] is True
    assert default["model"] == "server-model" and KEY not in str(default)
    assert alice.get("/config").json()["llm"]["source"] == "server"
    assert bob.get("/config").json()["llm"]["source"] == "account"
    store = LlmSettingsStore(cfg)
    owner = alice.get("/auth/me").json()["account_id"]
    assert store.load(owner) is None

    restored = alice.put("/llm/source", json={"source": "account"}).json()
    assert restored["source"] == "account"
    assert restored["model"] == PROFILE["model"] and KEY not in str(restored)
    assert store.load(owner)["api_key"] == KEY

@pytest.fixture
def env(monkeypatch,tmp_path):
    cfg=Settings(db_path=tmp_path/'tasks.db',auth_token=None,
        auth_password_hash=accounts.hash_password('admin-password'),auth_session_secret='settings-tests',
        llm_provider='mock',deepseek_api_key=None,openai_api_key=None)
    for module in (accounts,main,security):monkeypatch.setattr(module,'settings',cfg)
    clients=[]
    for email in ('alice@example.test','bob@example.test'):
        store=accounts.account_store(); now=int(time.time())
        store.reserve_code(email,'digest',email,[],now)
        user=store.register(email,'digest','user-password',accounts.hash_password,now)
        client=TestClient(main.app);client.cookies.set(accounts.SESSION_COOKIE_NAME,accounts.create_user_session(user))
        clients.append((client,user))
    return cfg,clients

def test_account_profile_is_encrypted_write_only_and_shared_between_sessions(env):
    cfg,((alice,user),(bob,_))=env
    result=alice.put('/llm/settings',json=PROFILE)
    assert result.status_code==200,result.text
    assert result.json()['credential_saved'] and result.json()['source']=='account'
    assert KEY not in result.text
    second=TestClient(main.app);second.cookies.set(accounts.SESSION_COOKIE_NAME,accounts.create_user_session(user))
    assert second.get('/llm/settings').json()['model']=='actual-model-id'
    assert second.get('/config').json()['llm']['source']=='account'
    assert not bob.get('/llm/settings').json()['credential_saved']
    assert KEY.encode() not in cfg.db_path.read_bytes()
    from app.llm_settings import LlmSettingsStore
    saved=LlmSettingsStore(cfg).load('account:'+user['user_id'])
    assert saved['api_key']==KEY
    assert KEY not in json.dumps(alice.get('/config').json())

def test_blank_key_retains_saved_secret_and_cannot_send_it_to_another_endpoint(env):
    _,((alice,_),(bob,_))=env
    alice.put('/llm/settings',json=PROFILE).raise_for_status()
    changed={**PROFILE,'api_key':'','model':'another-model'}
    assert alice.put('/llm/settings',json=changed).status_code==200
    changed['base_url']='https://other.example/v1'
    assert alice.put('/llm/settings',json=changed).status_code==422
    assert alice.post('/llm/models',json=changed).status_code==422
    assert alice.get('/llm/settings').json()['base_url']==PROFILE['base_url']
    bob.delete('/llm/settings').raise_for_status()
    assert alice.get('/llm/settings').json()['credential_saved']
    alice.delete('/llm/settings').raise_for_status()
    assert not alice.get('/llm/settings').json()['credential_saved']

def test_saved_profile_is_used_by_analysis_and_server_credentials_are_not_redirected(env):
    cfg,((alice,user),_)=env
    alice.put('/llm/settings',json=PROFILE).raise_for_status()
    from app.workflow import _select_llm
    request=AnalyzeRequest(url='https://example.com',client_id='account:'+user['user_id'],mode=AnalysisMode.summary)
    with accounts.task_account_scope(request.client_id):
        analyzer=_select_llm(request,False,cfg)
        assert analyzer._model()=='actual-model-id'
        assert analyzer._api_key_override==KEY
        assert analyzer._public_url_required
    assert _select_llm(request.model_copy(update={'mode':AnalysisMode.transcript}),False,cfg) is None

def test_fetches_real_ids_and_handles_messages_pagination_without_echoing_secret(env,monkeypatch):
    cfg,((alice,_),_)=env
    from app import llm_settings
    alice.put('/llm/settings',json={**PROFILE,'protocol':'messages'}).raise_for_status()
    seen=[]
    def handle(request):
        seen.append(request)
        assert request.headers['x-api-key']==KEY
        if len(seen)==1:return httpx.Response(200,json={'data':[{'id':'model-1','display_name':'Model one'}], 'has_more':True,'last_id':'model-1'})
        return httpx.Response(200,json={'data':[{'id':'model-1'},{'id':'model-2'},{'id':KEY}], 'has_more':False})
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(handle))
    response=alice.post('/llm/models',json={k:v for k,v in PROFILE.items() if k not in ('api_key','model')}|{'protocol':'messages'})
    assert response.status_code==200,response.text
    assert [m['id'] for m in response.json()['models']]==['model-1','model-2']
    assert seen[1].url.params['after_id']=='model-1'
    assert KEY not in response.text

@pytest.mark.parametrize('status',[401,403,404,429,500])
def test_catalog_errors_are_actionable_and_never_echo_provider_body(env,monkeypatch,status):
    _,((alice,_),_)=env
    from app import llm_settings
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(lambda r:httpx.Response(status,text=KEY)))
    response=alice.post('/llm/models',json=PROFILE)
    assert response.status_code in (422,502)
    assert KEY not in response.text

def test_catalog_rejects_private_addresses_and_redirects(env,monkeypatch):
    _,((alice,_),_)=env
    from app import llm_settings
    result=alice.post('/llm/models',json={**PROFILE,'base_url':'http://127.0.0.1:1/v1'})
    assert result.status_code==422
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(lambda r:httpx.Response(302,headers={'Location':'http://127.0.0.1/private'})))
    result=alice.post('/llm/models',json=PROFILE)
    assert result.status_code in (422,502)

def test_user_cannot_impersonate_account_using_header(env):
    _,((_,user),_)=env
    client=TestClient(main.app)
    assert client.get('/llm/settings',headers={'X-Client-Id':'account:'+user['user_id']}).status_code==401


def test_connection_test_uses_saved_key_and_the_selected_model(env,monkeypatch):
    _,((alice,_),_)=env
    alice.put('/llm/settings',json=PROFILE).raise_for_status()
    from app.adapters.llm import OpenAICompatibleAnalyzer
    seen=[]
    def probe(self):
        seen.append(self)
        return {'ok':True,'model':self._model()}
    monkeypatch.setattr(OpenAICompatibleAnalyzer,'probe',probe)
    result=alice.post('/llm/test',json={'llm_model':'selected-new-id'})
    assert result.status_code==200 and result.json()['model']=='selected-new-id'
    assert seen[0]._api_key_override==KEY
    assert alice.post('/llm/test',json={'llm_base_url':'https://attacker.example/v1'}).status_code==422


def test_admin_sessions_share_profile_but_normal_accounts_cannot_read_it(env):
    _,((alice,_),_)=env
    admin=TestClient(main.app);admin.cookies.set(accounts.SESSION_COOKIE_NAME,accounts.create_session())
    admin.put('/llm/settings',json=PROFILE,headers={'X-Client-Id':'desktop'}).raise_for_status()
    phone=TestClient(main.app);phone.cookies.set(accounts.SESSION_COOKIE_NAME,accounts.create_session())
    assert phone.get('/llm/settings',headers={'X-Client-Id':'phone'}).json()['credential_saved']
    assert not alice.get('/llm/settings').json()['credential_saved']


def test_saved_credentials_cover_chat_stream_and_regeneration_without_serializing_keys(env,monkeypatch):
    cfg,((alice,user),_)=env
    from app.schemas import AnalysisResult,MediaInfo
    from app.task_store import SQLiteTaskStore
    from app.adapters.llm import OpenAICompatibleAnalyzer
    store=SQLiteTaskStore(cfg.db_path)
    monkeypatch.setattr(main,'task_store',store)
    alice.put('/llm/settings',json=PROFILE).raise_for_status()
    owner='account:'+user['user_id']
    task=store.create(AnalyzeRequest(url='https://example.com/video',client_id=owner,use_mock=False))
    store.set_succeeded(task.task_id,AnalysisResult(mode=AnalysisMode.summary,transcript='The complete transcript.',
        output='Summary',media=MediaInfo(source_url='https://example.com/video')))
    used=[]
    def answer(self,*args,**kwargs):
        used.append((self._api_key_override,self._model()))
        return 'Saved model answer'
    monkeypatch.setattr(OpenAICompatibleAnalyzer,'chat',answer)
    monkeypatch.setattr(OpenAICompatibleAnalyzer,'chat_stream',lambda self,*a,**kw:iter([answer(self)]))
    assert alice.post(f'/tasks/{task.task_id}/chat',json={'question':'What?'}).json()['answer']=='Saved model answer'
    assert 'Saved model answer' in alice.post(f'/tasks/{task.task_id}/chat/stream',json={'question':'What?'}).text
    from app.regeneration import RegenerationStore,RegenerateRequest,run_regeneration_task
    new_id,request=RegenerationStore(cfg).create(task.task_id,owner,RegenerateRequest())
    monkeypatch.setattr(OpenAICompatibleAnalyzer,'analyze_stream',lambda self,*a,**kw:iter([answer(self)]))
    with accounts.task_account_scope(owner):run_regeneration_task(new_id,request,store,cfg)
    assert store.get(new_id).status.value=='succeeded'
    assert all(key==KEY and model==PROFILE['model'] for key,model in used)
    assert len(used)>=3
    response=alice.get(f'/tasks/{new_id}')
    assert KEY not in response.text


def test_catalog_does_not_save_a_draft_key_and_handles_empty_or_invalid_payload(env,monkeypatch):
    _,((alice,_),_)=env
    from app import llm_settings
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(lambda r:httpx.Response(200,json={'data':[]})))
    response=alice.post('/llm/models',json=PROFILE)
    assert response.status_code==200 and response.json()['models']==[]
    assert not alice.get('/llm/settings').json()['credential_saved']
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(lambda r:httpx.Response(200,text='<html>'+KEY+'</html>')))
    response=alice.post('/llm/models',json=PROFILE)
    assert response.status_code==502 and KEY not in response.text


def test_catalog_total_deadline_interrupts_a_trickling_response(env,monkeypatch):
    _,((alice,_),_)=env
    from app import llm_settings
    clock=[0]
    monkeypatch.setattr(llm_settings,'monotonic',lambda:clock[0])
    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"data":['
            clock[0]=120
            yield b'{"id":"slow-model"}]}'
    monkeypatch.setattr(llm_settings,'PublicOnlyTransport',lambda:httpx.MockTransport(lambda r:httpx.Response(200,stream=Trickle())))
    response=alice.post('/llm/models',json=PROFILE)
    assert response.status_code==502
    assert '超时' in response.json()['detail']
