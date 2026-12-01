"""Isolated browser fixture: synthetic accounts and model provider, no external calls."""
from pathlib import Path
import hashlib
import os
import sys
from uuid import uuid4
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
DATA=ROOT/'output'/'model-settings-browser'/uuid4().hex
PASSWORD='model-fixture-password'
salt='model-browser-fixture'
digest=hashlib.pbkdf2_hmac('sha256',PASSWORD.encode(),salt.encode(),600_000).hex()
os.environ.update(PYTHON_DOTENV_DISABLED='1',VIDEOINSIGHT_MOCK_MODE='true',VIDEOINSIGHT_AUTH_TOKEN='',
    VIDEOINSIGHT_AUTH_USERNAME='fixture-admin',VIDEOINSIGHT_AUTH_PASSWORD_HASH=f'pbkdf2_sha256$600000${salt}${digest}',
    VIDEOINSIGHT_SESSION_SECRET='model-fixture-session',VIDEOINSIGHT_REGISTRATION_ENABLED='false',
    VIDEOINSIGHT_DB_PATH=str(DATA/'tasks.db'),VIDEOINSIGHT_TMP_DIR=str(DATA/'tmp'),
    VIDEOINSIGHT_RESULTS_DIR=str(DATA/'results'),VIDEOINSIGHT_MEDIA_DIR=str(DATA/'media'),
    VIDEOINSIGHT_CLEANUP_INTERVAL_HOURS='0',LLM_PROVIDER='mock',DEEPSEEK_API_KEY='',OPENAI_API_KEY='',
    COMMENT_CRAWLER_URL='',COMMENT_CRAWLER_TOKEN='',COOKIE_QR_BROWSER_URL='')

import httpx
from app import account_auth, llm_settings, main
from app.adapters.llm import OpenAICompatibleAnalyzer

for email in ('alice@example.test','bob@example.test'):
    store=account_auth.account_store();now=int(time.time())
    store.reserve_code(email,'fixture-code',email,[],now)
    store.register(email,'fixture-code',PASSWORD,account_auth.hash_password,now)

def provider(request):
    if request.headers.get('authorization')!='Bearer model-fixture-key':return httpx.Response(401,text='synthetic-key-not-accepted')
    if 'unsupported.example' in str(request.url):return httpx.Response(404)
    return httpx.Response(200,json={'data':[{'id':'real-model-a','display_name':'Model A'},{'id':'real-model-b','display_name':'Model B'}]})

llm_settings.PublicOnlyTransport=lambda:httpx.MockTransport(provider)
OpenAICompatibleAnalyzer.probe=lambda self:{'ok':True,'model':self._model(),'protocol':self._protocol(),'latency_ms':1}

if __name__=='__main__':
    import uvicorn
    uvicorn.run(main.app,host='127.0.0.1',port=8009)
