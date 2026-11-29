"""笔记 DTO：创建、展示、修改与分页。引用快照由服务端按锚点生成。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas import DocumentAnchor, DocumentBlock


class NoteCreate(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=128)
    source_kind: Literal['transcript', 'answer']
    anchor: DocumentAnchor | None = Field(default=None, description="transcript 必须有 1–32 个不重复块；answer 可为空")
    answer_excerpt: str = Field(default='', max_length=8000, description="AI 回答摘录，按不可信文本保存")
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=8000)


class Note(BaseModel):
    note_id: str
    source_task_id: str
    document_version: str
    source_title: str
    source_url: str
    source_kind: Literal['transcript', 'answer']
    source_blocks_snapshot: list[DocumentBlock]
    answer_excerpt: str
    title: str
    body: str
    revision: int
    created_at: str
    updated_at: str
    source_state: Literal['available', 'changed', 'unavailable']


class NoteUpdate(BaseModel):
    revision: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=8000)


class NotePage(BaseModel):
    items: list[Note]
    next_cursor: str | None
