"""Project grouping and full-transcript multi-video AI Q&A routes."""
from __future__ import annotations

from collections.abc import Callable
import logging
from time import perf_counter

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.adapters.llm import MockLlmAnalyzer, OpenAICompatibleAnalyzer
from app.chat_memory import (
    MEMORY_MAX_TURNS,
    PROJECT_TRANSCRIPT_BUDGET_CHARS,
    build_memory_messages,
)
from app.errors import VideoInsightError
from app.llm_settings import LlmSettingsStore, analyzer_for
from app.project_store import ProjectStore, build_project_context
from app.prompts import PROJECT_SYSTEM_PROMPT, build_static_source_block
from app.schemas import ChatMessage
from app.streaming import STREAM_HEADERS, encode_event

LOGGER = logging.getLogger(__name__)


class ProjectCreateInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=400)


class ProjectUpdateInput(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=400)


class TaskProjectAssignInput(BaseModel):
    project_id: str | None = Field(default=None, max_length=64)


class ProjectChatInput(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    task_ids: list[str] | None = Field(default=None, max_length=50)
    history: list[ChatMessage] | None = Field(default=None, max_length=40)
    llm_provider: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = Field(default=None, exclude=True, repr=False)
    llm_protocol: str | None = None


def _build_project_prompt_question(project_name: str, question: str, video_count: int) -> str:
    return f"当前项目「{project_name}」共包含 {video_count} 个视频的全量逐字稿。\n\n{question}"


def create_projects_router(
    *,
    get_store: Callable,
    get_settings: Callable,
    owner_id: Callable[[str | None], str | None],
    client_id: Callable[[str | None], str | None],
) -> APIRouter:
    router = APIRouter()

    def project_store() -> ProjectStore:
        return ProjectStore(get_store().db_path)

    def require_owner(x_client_id: str | None) -> str:
        owner = owner_id(x_client_id)
        if not owner or not str(owner).strip():
            raise HTTPException(401, "缺少客户端或账号身份标识，请刷新页面或登录后重试。")
        return str(owner).strip()

    def resolve_llm(body: ProjectChatInput, x_client_id: str | None, tasks: list):
        cfg = get_settings()
        if body.llm_api_key:
            return OpenAICompatibleAnalyzer(
                cfg,
                provider=body.llm_provider,
                base_url=body.llm_base_url,
                model=body.llm_model,
                api_key=body.llm_api_key,
                protocol=body.llm_protocol,
            )
        cid = client_id(x_client_id)
        saved = LlmSettingsStore(cfg).load(cid)
        all_mock = bool(tasks) and all(
            (cfg.mock_mode if t.request.use_mock is None else t.request.use_mock) for t in tasks
        )
        if saved or not all_mock:
            return analyzer_for(cfg, cid)
        return MockLlmAnalyzer()

    @router.get("/projects")
    def list_projects(x_client_id: str | None = Header(default=None)):
        return {"items": project_store().list_projects(require_owner(x_client_id))}

    @router.post("/projects", status_code=201)
    def create_project(body: ProjectCreateInput, x_client_id: str | None = Header(default=None)):
        try:
            return project_store().create(require_owner(x_client_id), body.name, body.description)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.get("/projects/{project_id}")
    def get_project(project_id: str, x_client_id: str | None = Header(default=None)):
        owner = require_owner(x_client_id)
        ps = project_store()
        project = ps.get(project_id, owner)
        if project is None:
            raise HTTPException(404, "项目不存在。")
        summaries = get_store().list_summaries(limit=100, client_id=owner, project_id=project_id)
        ready_tasks = ps.project_tasks_for_chat(project_id, owner)
        _, sources, diag = build_project_context(ready_tasks, max_chars=PROJECT_TRANSCRIPT_BUDGET_CHARS)
        return {
            **project,
            "tasks": [s.model_dump(mode="json") for s in summaries],
            "messages": ps.list_messages(project_id, owner),
            "sources": sources,
            "context_stats": diag,
        }

    @router.patch("/projects/{project_id}")
    def update_project(project_id: str, body: ProjectUpdateInput, x_client_id: str | None = Header(default=None)):
        try:
            updated = project_store().update(
                project_id, require_owner(x_client_id), name=body.name, description=body.description,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if updated is None:
            raise HTTPException(404, "项目不存在。")
        return updated

    @router.delete("/projects/{project_id}", status_code=204)
    def delete_project(project_id: str, x_client_id: str | None = Header(default=None)):
        if not project_store().delete(project_id, require_owner(x_client_id)):
            raise HTTPException(404, "项目不存在。")

    @router.patch("/tasks/{task_id}/project")
    def assign_task_project(task_id: str, body: TaskProjectAssignInput, x_client_id: str | None = Header(default=None)):
        try:
            ok = project_store().assign_task(task_id, body.project_id, require_owner(x_client_id))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        if not ok:
            raise HTTPException(404, "Task not found")
        return {"task_id": task_id, "project_id": body.project_id}

    @router.delete("/projects/{project_id}/messages", status_code=204)
    def clear_project_messages(project_id: str, x_client_id: str | None = Header(default=None)):
        if not project_store().clear_messages(project_id, require_owner(x_client_id)):
            raise HTTPException(404, "项目不存在。")

    def prepare_chat(project_id: str, body: ProjectChatInput, x_client_id: str | None):
        question = body.question.strip()
        if not question:
            raise HTTPException(422, "请输入要提问的内容。")
        owner = require_owner(x_client_id)
        ps = project_store()
        project = ps.get(project_id, owner)
        if project is None:
            raise HTTPException(404, "项目不存在。")
        try:
            tasks = ps.project_tasks_for_chat(project_id, owner, task_ids=body.task_ids)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        # Fixed transcript budget keeps the static source prefix byte-identical across turns for KV Prompt Caching.
        context_text, sources, diagnostics = build_project_context(tasks, max_chars=PROJECT_TRANSCRIPT_BUDGET_CHARS)
        if not context_text.strip():
            raise HTTPException(422, "该项目下还没有已完成且包含逐字稿的视频，请先添加已完成视频。")
        # Prefer server-persisted SQLite history (latest 20 messages); fall back to body.history only if explicitly sent.
        db_history = [
            {"role": m["role"], "content": m["content"]}
            for m in ps.list_messages(project_id, owner, limit=MEMORY_MAX_TURNS * 2)
        ]
        raw_history = (
            [m.model_dump() for m in body.history]
            if (body.history is not None and not db_history)
            else db_history
        )
        llm = resolve_llm(body, x_client_id, tasks)
        metadata = {
            "chat_scope": "project",
            "video_title": f"项目「{project['name']}」（共 {diagnostics['video_count']} 个视频）",
            "author": "多视频合集",
            "platform": "项目空间",
            "duration": f"全量逐字稿 {diagnostics['included_chars']} 字",
        }
        static_source_block = build_static_source_block(context_text, metadata, is_project=True)
        prompt_question = _build_project_prompt_question(project["name"], question, diagnostics["video_count"])
        model_messages, memory_diag = build_memory_messages(
            system_prompt=PROJECT_SYSTEM_PROMPT,
            static_source_block=static_source_block,
            question=prompt_question,
            history=raw_history,
        )
        diagnostics = {**diagnostics, "memory": memory_diag}
        return ps, owner, project, llm, question, model_messages, metadata, sources, diagnostics

    @router.post("/projects/{project_id}/chat")
    def chat_with_project(project_id: str, body: ProjectChatInput, x_client_id: str | None = Header(default=None)):
        ps, owner, project, llm, raw_q, model_messages, metadata, sources, diag = prepare_chat(
            project_id, body, x_client_id,
        )
        started = perf_counter()
        try:
            answer = llm.chat_with_messages(
                model_messages,
                system_prompt=PROJECT_SYSTEM_PROMPT,
                metadata=metadata,
                cache_prefix_index=0,
            )
        except VideoInsightError as exc:
            raise HTTPException(502, f"项目 AI 问答失败：{exc}") from None
        persisted = ps.append_turn(
            project_id, owner, raw_q, answer, expected_generation=project["chat_generation"],
        )
        return {
            "answer": answer,
            "sources": sources,
            "diagnostics": {
                **diag,
                "answer_seconds": round(perf_counter() - started, 4),
                "persisted": persisted,
                "usage": getattr(llm, "last_usage", None),
            },
        }

    @router.post("/projects/{project_id}/chat/stream")
    def stream_project_chat(project_id: str, body: ProjectChatInput, x_client_id: str | None = Header(default=None)):
        ps, owner, project, llm, raw_q, model_messages, metadata, sources, diag = prepare_chat(
            project_id, body, x_client_id,
        )

        def events():
            started = perf_counter()
            pieces: list[str] = []
            try:
                yield encode_event("meta", {"sources": sources, "diagnostics": diag})
                for chunk in llm.chat_with_messages_stream(
                    model_messages,
                    system_prompt=PROJECT_SYSTEM_PROMPT,
                    metadata=metadata,
                    cache_prefix_index=0,
                ):
                    if chunk:
                        pieces.append(chunk)
                        yield encode_event("delta", {"text": chunk})
                answer = "".join(pieces)
                persisted = ps.append_turn(
                    project_id, owner, raw_q, answer, expected_generation=project["chat_generation"],
                )
                yield encode_event("done", {
                    "sources": sources,
                    "diagnostics": {
                        **diag,
                        "answer_seconds": round(perf_counter() - started, 4),
                        "persisted": persisted,
                        "usage": getattr(llm, "last_usage", None),
                    },
                })
            except VideoInsightError as exc:
                yield encode_event("error", {"detail": f"项目 AI 问答失败：{exc}"})
            except Exception:
                LOGGER.exception("Project chat stream failed for %s", project_id)
                yield encode_event("error", {"detail": "项目 AI 对话暂时中断，请稍后重试。"})

        return StreamingResponse(events(), media_type="text/event-stream", headers=STREAM_HEADERS)

    return router
