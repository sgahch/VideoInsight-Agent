"""Offline, fixed-fixture evaluation. No cloud inference or billable requests."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import mean, median
import subprocess
import sys
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from app.adapters.llm import SYSTEM_PROMPT
from app.prompts import build_chat_prompt
from app.retrieval import VERSION, prepare_evidence
from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo, TranscriptSegment


def evaluate(output_dir, *, repeats=3, budget_chars=12000):
    output_dir=Path(output_dir)
    fixture=json.loads((ROOT/'tests/fixtures/retrieval_cases.json').read_text(encoding='utf-8'))
    texts=[]
    for topic in fixture['topics']:
        texts.extend([topic,'本段描述日常学习安排与普通生活记录，记录每天阅读、散步和整理笔记的活动。'*120])
    result=AnalysisResult(mode=AnalysisMode.summary,transcript='\n'.join(texts),output='这段教学介绍视频分析系统的工程设计。',
        media=MediaInfo(source_url='https://example.com/synthetic-fixture'),
        segments=[TranscriptSegment(start=i*60,end=(i+1)*60,text=text) for i,text in enumerate(texts)],
        diagnostics={'asr_timestamps':True})
    cases=[]
    for index,item in enumerate(fixture['questions']):
        times=[]
        for _ in range(repeats):
            evidence=prepare_evidence('evaluation-fixture',result,item['question'],[],output_dir/'index',budget_chars=budget_chars)
            times.append(evidence['diagnostics']['retrieval_seconds'])
        target=None if item['topic'] is None else item['topic']*2
        retrieved=any(s['segment_start']<=target<=s['segment_end'] for s in evidence['sources']) if target is not None else False
        baseline=len(SYSTEM_PROMPT)+len(build_chat_prompt(item['question'],result.transcript,{},[]))
        cases.append(dict(id=index+1,question=item['question'],expected_segment=target,
            answerable=target is not None,evidence_found=retrieved,
            abstained=evidence['diagnostics']['strategy']=='insufficient',
            baseline_input_chars=baseline,retrieval_input_chars=evidence['diagnostics']['input_chars'],
            source_ids=[s['id'] for s in evidence['sources']],
            strategy=evidence['diagnostics']['strategy'],retrieval_seconds=times))
    groups={}
    for name in ('followups','foreign_video'):
        checks=[]
        for item in fixture[name]:
            history=[{'role':'user','content':item['prior_question']},{'role':'assistant','content':'请核对视频原文。'}] if 'prior_question' in item else []
            evidence=prepare_evidence('evaluation-fixture',result,item['question'],history,output_dir/'index',budget_chars=budget_chars)
            target=None if item['topic'] is None else item['topic']*2
            passed=not evidence['sources'] if target is None else any(s['segment_start']<=target<=s['segment_end'] for s in evidence['sources'])
            checks.append(dict(question=item['question'],history=history,expected_segment=target,
                other_video_text=item.get('other_video_text'),passed=passed,strategy=evidence['diagnostics']['strategy']))
        groups[name]={'total':len(checks),'passed':sum(c['passed'] for c in checks),'cases':checks}
    groups['ownership']=evaluate_ownership(output_dir,result)
    positive=[c for c in cases if c['answerable']]
    negative=[c for c in cases if not c['answerable']]
    baseline=mean(c['baseline_input_chars'] for c in positive)
    selected=mean(c['retrieval_input_chars'] for c in positive)
    revision=subprocess.run(['git','rev-parse','--short','HEAD'],cwd=ROOT,capture_output=True,text=True,check=False).stdout.strip()
    return dict(dataset={k:fixture[k] for k in ('dataset','kind')},
        environment={'python':sys.version.split()[0],'revision':revision,'retrieval_version':VERSION,
                     'budget_chars':budget_chars,'repeats':repeats,'timestamp':datetime.now(timezone.utc).isoformat()},
        metrics=dict(questions=len(cases),answerable_questions=len(positive),unanswerable_questions=len(negative),
            evidence_recall=sum(c['evidence_found'] for c in positive)/max(1,len(positive)),
            no_answer_abstention_rate=sum(c['abstained'] for c in negative)/max(1,len(negative)),
            baseline_input_chars_mean=baseline,retrieval_input_chars_mean=selected,
            input_character_reduction=1-selected/baseline,
            local_retrieval_median_seconds=median(t for c in cases for t in c['retrieval_seconds']),
            actual_token_usage=None,actual_llm_latency_seconds=None,semantic_faithfulness=None), cases=cases,groups=groups)


def evaluate_ownership(output_dir,result):
    from fastapi.testclient import TestClient
    from app import main, security, account_auth
    from app.config import Settings
    from app.task_store import SQLiteTaskStore
    from app.task_queue import TaskQueue
    directory=Path(output_dir)/('ownership-'+uuid4().hex)
    cfg=replace(Settings(),mock_mode=True,auth_token=None,auth_password_hash=None,db_path=directory/'tasks.db',
                tmp_dir=directory/'tmp',results_dir=directory/'results',media_dir=directory/'media')
    cfg.ensure_dirs()
    store=SQLiteTaskStore(cfg.db_path)
    own=store.create(AnalyzeRequest(url='https://example.com/own',client_id='owner-a',use_mock=True))
    foreign=store.create(AnalyzeRequest(url='https://example.com/foreign',client_id='owner-b',use_mock=True))
    store.set_succeeded(own.task_id,result)
    store.set_succeeded(foreign.task_id,result.model_copy(update={'transcript':'Redis 使用 LRU 淘汰缓存。','segments':[]}))
    queue=TaskQueue(1,core_workers=1,queue_capacity=1)
    with patch.object(main,'settings',cfg),patch.object(security,'settings',cfg),patch.object(account_auth,'settings',cfg),patch.object(main,'task_store',store),patch.object(main,'task_queue',queue):
        with TestClient(main.app) as client:
            headers={'X-Client-Id':'owner-a'}
            denied=client.post(f'/tasks/{foreign.task_id}/chat',headers=headers,json={'question':'Redis','retrieval':True})
            allowed=client.post(f'/tasks/{own.task_id}/chat',headers=headers,json={'question':'断点续传','retrieval':True})
            irrelevant=client.post(f'/tasks/{own.task_id}/chat',headers=headers,json={'question':'Redis','retrieval':True})
    return {'other_owner_status':denied.status_code,'owner_status':allowed.status_code,
            'foreign_keyword_leaked':bool(irrelevant.json().get('sources'))}


def benchmark_regeneration(output_dir, *, repeats=3):
    from app import workflow
    from app.config import Settings
    from app.regeneration import RegenerationStore, RegenerateRequest, run_regeneration_task
    from app.task_store import SQLiteTaskStore
    directory=Path(output_dir)/('regeneration-'+uuid4().hex)
    cfg=replace(Settings(),mock_mode=True,db_path=directory/'tasks.db',tmp_dir=directory/'tmp',
                media_dir=directory/'media',results_dir=directory/'results')
    cfg.ensure_dirs()
    store=SQLiteTaskStore(cfg.db_path)
    counts={'download_calls':0,'asr_calls':0}
    download_selector,asr_selector=workflow.select_downloader,workflow.select_transcriber
    class Counted:
        def __init__(self,inner,method,key): self.inner,self.method,self.key=inner,method,key
        def __getattr__(self,name):
            value=getattr(self.inner,name)
            if name!=self.method:return value
            def call(*args,**kwargs): counts[self.key]+=1;return value(*args,**kwargs)
            return call
    def downloader(*args,**kwargs):return Counted(download_selector(*args,**kwargs),'download_audio','download_calls')
    def transcriber(*args,**kwargs):return Counted(asr_selector(*args,**kwargs),'transcribe','asr_calls')
    request=AnalyzeRequest(url='https://example.com/synthetic-fixture',client_id='evaluation',use_mock=True,with_comments=False)
    full_times=[];regenerate_times=[]
    with patch.object(workflow,'select_downloader',downloader),patch.object(workflow,'select_transcriber',transcriber):
        for _ in range(repeats):
            start=perf_counter(); baseline=workflow.analyze(request,uuid4().hex,cfg);full_times.append(perf_counter()-start)
        before=dict(counts)
        original=store.create(request)
        baseline.output=''
        store.set_partial_result(original.task_id,baseline)
        store.set_failed(original.task_id,'synthetic generation failure')
        snapshots=RegenerationStore(cfg)
        for _ in range(repeats):
            with snapshots.lock:
                task_id,new_request=snapshots.create(original.task_id,'evaluation',RegenerateRequest())
            start=perf_counter();run_regeneration_task(task_id,new_request,store,cfg);regenerate_times.append(perf_counter()-start)
            if store.get(task_id).status.value!='succeeded':raise RuntimeError('mock regeneration failed')
        after={key:counts[key]-before[key] for key in counts}
    return dict(kind='mock_workflow_call_counts',repeats=repeats,
        full_retry={**before,'elapsed_seconds':full_times},regeneration={**after,'elapsed_seconds':regenerate_times},
        actual_asr_latency_seconds=None,actual_cost=None)


def markdown(report):
    metrics=report['metrics']
    lines=['# 检索与阶段复用评测','',
        '固定合成中文语料，显式证据标注。本次没有真实模型推理；字符规模不是 token 账单，Mock 工作流耗时不代表真实音视频处理速度。','',
        '| 指标 | 结果 |','| --- | --- |',
        f"| 问题数量 | {metrics['questions']}，其中有答案 {metrics['answerable_questions']}，无答案 {metrics['unanswerable_questions']} |",
        f"| 有答案问题的证据召回率（含邻接块） | {metrics['evidence_recall']:.1%} |",
        f"| 无答案问题拒答率 | {metrics['no_answer_abstention_rate']:.1%} |",
        f"| 全文基线平均输入字符 | {metrics['baseline_input_chars_mean']:.0f} |",
        f"| 检索平均输入字符 | {metrics['retrieval_input_chars_mean']:.0f} |",
        f"| 输入字符减少 | {metrics['input_character_reduction']:.1%} |",
        f"| 本地检索中位耗时 | {metrics['local_retrieval_median_seconds']*1000:.2f} ms |",'',
        '召回率只表示标注片段进入上下文，不能证明模型回答正确。未测实际 token、LLM 首字延迟及语义忠实度。','']
    if 'regeneration' in report:
        b=report['regeneration']
        lines += ['| Mock 工作流阶段调用 | 全流程重试 | 阶段重生成 |','| --- | --- | --- |',
            f"| 下载调用 | {b['full_retry']['download_calls']} | {b['regeneration']['download_calls']} |",
            f"| ASR 调用 | {b['full_retry']['asr_calls']} | {b['regeneration']['asr_calls']} |",'']
    if 'groups' in report:
        groups=report['groups']
        lines += ['| 补充评测组 | 结果 |','| --- | --- |',
            f"| 带历史追问与独立短问 | {groups['followups']['passed']}/{groups['followups']['total']} |",
            f"| 仅另一视频包含答案 | {groups['foreign_video']['passed']}/{groups['foreign_video']['total']} |",
            f"| 其他归属／正确归属 HTTP 状态 | {groups['ownership']['other_owner_status']} / {groups['ownership']['owner_status']} |",
            f"| 另一视频术语泄露 | {groups['ownership']['foreign_keyword_leaked']} |",'']
    missed=[c for c in report['cases'] if c['answerable'] and not c['evidence_found']]
    lines += ['词法检索未召回的有答案问题：']+[f"- {c['id']}：{c['question']}" for c in missed]
    if not missed:lines.append('本组合成问题中无漏召回；仍需真实语料验证。')
    lines += ['', '运行配置：`'+json.dumps(report['environment'],ensure_ascii=False)+'`','']
    return '\n'.join(lines)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=ROOT/'output/evaluation')
    parser.add_argument('--repeats',type=int,default=3)
    parser.add_argument('--budget-chars',type=int,default=12000)
    args=parser.parse_args()
    if not 1<=args.repeats<=20:parser.error('--repeats must be between 1 and 20')
    args.output.mkdir(parents=True,exist_ok=True)
    report=evaluate(args.output,repeats=args.repeats,budget_chars=args.budget_chars)
    report['regeneration']=benchmark_regeneration(args.output,repeats=args.repeats)
    (args.output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    (args.output/'report.md').write_text(markdown(report),encoding='utf-8')
    print(json.dumps({'metrics':report['metrics'],'report':str(args.output/'report.md')},ensure_ascii=True))


if __name__=='__main__':main()
