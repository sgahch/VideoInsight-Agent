"""Isolated synthetic browser fixture. Importing this module has no side effects."""
from pathlib import Path
import json
import os
import sys
import wave
from uuid import uuid4


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8008)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    directory = root / 'output' / 'reading-fixture' / uuid4().hex
    directory.mkdir(parents=True)
    os.environ.update(PYTHON_DOTENV_DISABLED='1', VIDEOINSIGHT_MOCK_MODE='true',
        VIDEOINSIGHT_AUTH_TOKEN='', VIDEOINSIGHT_AUTH_PASSWORD_HASH='',
        VIDEOINSIGHT_REGISTRATION_ENABLED='false', VIDEOINSIGHT_DB_PATH=str(directory/'tasks.db'),
        VIDEOINSIGHT_TMP_DIR=str(directory/'tmp'), VIDEOINSIGHT_RESULTS_DIR=str(directory/'results'),
        VIDEOINSIGHT_MEDIA_DIR=str(directory/'media'), VIDEOINSIGHT_CLEANUP_INTERVAL_HOURS='0',
        COMMENT_CRAWLER_URL='', COMMENT_CRAWLER_TOKEN='', COOKIE_QR_BROWSER_URL='',
        # /config 报告已配置模型（前端才会放行聊天）；真实推理仍由 use_mock 走 MockLlmAnalyzer。
        LLM_PROVIDER='deepseek', DEEPSEEK_API_KEY='fixture-key')
    from app import main as app_main
    from app.schemas import AnalyzeRequest, AnalysisResult, AnalysisMode, MediaInfo, TranscriptSegment
    from app.adapters.llm import MockLlmAnalyzer
    import re
    texts = ['先明确 Agent 的任务边界，再选择需要的工具。',
             '为检索设置调用预算和停止条件，避免无限循环。',
             '转写已完成后，生成失败可以复用逐字稿，无需再次下载与 ASR。']
    timed_texts = texts + [f'第{i}句补充内容，用于多块阅读与时间定位验证。' for i in range(4, 41)]
    ids = {}
    for case in ('timed', 'untimed', 'failed_complete', 'failed_partial', 'no_media', 'long'):
        task = app_main.task_store.create(AnalyzeRequest(url='https://example.com/synthetic-reading',
            label='阅读验收 · '+case, client_id='reading-browser', use_mock=True, with_comments=False))
        media_path = None
        if case == 'timed':
            folder = directory/'media'/task.task_id
            folder.mkdir(parents=True)
            wav = folder/'fixture.wav'
            with wave.open(str(wav), 'wb') as output:
                output.setnchannels(1); output.setsampwidth(2); output.setframerate(16000)
                output.writeframes(b'\0\0' * 16000 * 160)
            media_path = str(wav)
        if case == 'long':
            long_texts = [f'第{i}段：为检索设置调用预算和停止条件，避免无限循环，并核对引用出处与时间范围。'
                          for i in range(1, 61)]
            app_main.task_store.set_succeeded(task.task_id, AnalysisResult(
                mode=AnalysisMode.summary, transcript='\n'.join(long_texts),
                segments=[TranscriptSegment(start=i*4, end=(i+1)*4, text=t) for i, t in enumerate(long_texts)],
                output='长稿用于验证窗口渲染与搜索定位。', title='长稿阅读基准 · long',
                media=MediaInfo(source_url='https://example.com/synthetic-reading', title='长稿学习验收资料',
                    audio_path=None, duration=240),
                diagnostics={'asr_timestamps': True, 'transcript_complete': True}))
            ids[case] = task.task_id
            continue
        case_texts = timed_texts if case == 'timed' else texts
        result = AnalysisResult(mode=AnalysisMode.summary, transcript='\n'.join(case_texts),
            segments=[] if case == 'untimed' else [TranscriptSegment(start=i*4,end=(i+1)*4,text=t) for i,t in enumerate(case_texts)],
            output='视频说明了工具边界、调用预算和失败恢复。', title='理解 Agent 的工作方式 · '+case,
            media=MediaInfo(source_url='https://example.com/synthetic-reading',title='学习验收资料',audio_path=media_path,duration=160),
            diagnostics={'asr_timestamps':case!='untimed','transcript_complete':case!='failed_partial'})
        if case.startswith('failed'):
            app_main.task_store.set_partial_result(task.task_id, result)
            app_main.task_store.set_failed(task.task_id,'合成故障：生成中断')
        else:
            app_main.task_store.set_succeeded(task.task_id,result)
        ids[case] = task.task_id
    def answer(self, question, transcript, metadata=None, history=None):
        source = re.search(r'^\[(S\d+)\]',transcript,re.M)
        return '任务应设置明确的调用预算与停止条件。'+(f'[{source[1]}]' if source else '')
    MockLlmAnalyzer.chat = answer
    active = {'base_url':f'http://127.0.0.1:{args.port}','tasks':ids,'run_dir':str(directory)}
    (root/'output'/'reading-fixture'/'active.json').write_text(json.dumps(active),encoding='utf8')
    print(json.dumps(active),flush=True)
    import uvicorn
    uvicorn.run(app_main.app,host='127.0.0.1',port=args.port)


if __name__ == '__main__':
    main()
