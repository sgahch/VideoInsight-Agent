"""Canonical immutable transcript blocks. Pure functions; no IO or credentials."""
from __future__ import annotations
import hashlib
import json
import math
from app.schemas import AnalysisResult, DocumentAnchor, DocumentBlock, ReadingTaskState, TaskDocument, TaskRecord

FORMAT = 'lexical-v1'


class DocumentVersionConflict(ValueError):
    pass


def document_version(result: AnalysisResult) -> str:
    content=[FORMAT,result.transcript,[[s.start,s.end,s.text] for s in result.segments],result.diagnostics.get('asr_timestamps',True)]
    return hashlib.sha256(json.dumps(content,ensure_ascii=False).encode()).hexdigest()


def canonical_blocks(result: AnalysisResult) -> list[dict]:
    timed=result.diagnostics.get('asr_timestamps',True) and bool(result.segments)
    pieces=[]
    if result.segments:
        for i,segment in enumerate(result.segments):
            valid=timed and all(math.isfinite(t) for t in (segment.start,segment.end)) and 0<=segment.start<segment.end
            for offset in range(0,len(segment.text),600):
                pieces.append((segment.text[offset:offset+600],segment.start if valid else None,segment.end if valid else None,i,i))
    else:
        for offset in range(0,len(result.transcript),600):
            pieces.append((result.transcript[offset:offset+600],None,None,offset,offset+600))
    blocks=[];pending=[];size=0
    def flush():
        if not pending:return
        starts=[p[1]for p in pending if p[1] is not None];ends=[p[2]for p in pending if p[2] is not None]
        blocks.append(dict(id=f'S{len(blocks)+1}',text='\n'.join(p[0]for p in pending),
            start=min(starts) if len(starts)==len(pending) else None,end=max(ends) if len(ends)==len(pending) else None,
            segment_start=pending[0][3],segment_end=pending[-1][4]))
    for piece in pieces:
        if pending and size+len(piece[0])>700:flush();pending=[];size=0
        pending.append(piece);size+=len(piece[0])
    flush();return blocks


def build_document(task_id: str,result: AnalysisResult) -> TaskDocument:
    return TaskDocument(task_id=task_id,document_version=document_version(result),blocks=[DocumentBlock.model_validate(b)for b in canonical_blocks(result)])


def resolve_anchor(document: TaskDocument,anchor: DocumentAnchor,*,max_blocks:int,max_chars:int) -> list[DocumentBlock]:
    if anchor.document_version!=document.document_version:raise DocumentVersionConflict('原文版本已经变化，请重新选择。')
    ids=anchor.block_ids
    if not ids or len(ids)>max_blocks or len(ids)!=len(set(ids)):raise ValueError('原文块数量无效或重复。')
    requested=set(ids);selected=[b for b in document.blocks if b.id in requested]
    if len(selected)!=len(ids):raise ValueError('所选原文块不存在。')
    if len('\n'.join(b.text for b in selected))>max_chars:raise ValueError(f'所选原文超过 {max_chars} 字符，请缩小片段。')
    return selected


def readable(task: TaskRecord) -> bool:
    return bool(task.result and task.result.transcript.strip() and (task.status=='succeeded' or task.result.diagnostics.get('transcript_complete') is True))


def reading_state(task: TaskRecord) -> ReadingTaskState:
    payload=task.model_dump(mode='json')
    if payload['result'] is not None:
        payload['result']={k:v for k,v in payload['result'].items()if k not in ('transcript','segments')}
    available=readable(task)
    payload['document']={'available':available,'complete':available,'version':document_version(task.result) if available else None}
    return ReadingTaskState.model_validate(payload)
