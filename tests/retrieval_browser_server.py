"""Local smoke fixture: synthetic transcript and answers, private storage."""
from pathlib import Path
import os
import re
import sys
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
DATA=ROOT/'output'/'retrieval-browser'/uuid4().hex
os.environ.update(PYTHON_DOTENV_DISABLED='1',VIDEOINSIGHT_MOCK_MODE='true',
    VIDEOINSIGHT_AUTH_TOKEN='',VIDEOINSIGHT_AUTH_PASSWORD_HASH='',VIDEOINSIGHT_REGISTRATION_ENABLED='false',
    VIDEOINSIGHT_DB_PATH=str(DATA/'tasks.db'),VIDEOINSIGHT_TMP_DIR=str(DATA/'tmp'),
    VIDEOINSIGHT_MEDIA_DIR=str(DATA/'media'),VIDEOINSIGHT_RESULTS_DIR=str(DATA/'results'),
    VIDEOINSIGHT_CLEANUP_INTERVAL_HOURS='0',DEEPSEEK_API_KEY='synthetic-fixture-never-sent',
    LLM_PROVIDER='deepseek',COMMENT_CRAWLER_URL='',COMMENT_CRAWLER_TOKEN='',COOKIE_QR_BROWSER_URL='')

from app import main
from app.schemas import AnalyzeRequest,AnalysisResult,AnalysisMode,TranscriptSegment,MediaInfo
from app.adapters.llm import MockLlmAnalyzer

texts=['计算机系统管理硬件资源。'*70 for _ in range(30)]+['断点续传使用 SHA256 文件指纹和分片哈希，恢复时跳过已确认的分片。']
task=main.task_store.create(AnalyzeRequest(url='https://example.com/synthetic-demo',client_id='retrieval-browser',use_mock=True))
main.task_store.set_succeeded(task.task_id,AnalysisResult(mode=AnalysisMode.summary,transcript='\n'.join(texts),output='隔离示例：视频介绍断点上传与系统设计。',
    segments=[TranscriptSegment(start=i*10,end=i*10+10,text=t) for i,t in enumerate(texts)],
    media=MediaInfo(source_url='https://example.com/synthetic-demo',title='隔离测试视频'),diagnostics={'transcript_complete':True}))
def answer(self,question,transcript,metadata=None,history=None):
    match=re.search(r'^\[(S\d+)\]',transcript,re.M)
    return '断点续传会校验文件指纹，并跳过已经确认的分片。 '+(f'[{match[1]}]' if match else '')
MockLlmAnalyzer.chat=answer

if __name__=='__main__':
    import uvicorn
    print('Fixture task: '+task.task_id,flush=True)
    uvicorn.run(main.app,host='127.0.0.1',port=8007)
