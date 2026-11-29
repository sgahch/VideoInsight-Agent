"""笔记路由：POST /tasks/{id}/notes 创建/幂等重放；/api/notes 列表、读写删。"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Query, Response

from app.note_schemas import Note, NoteCreate, NotePage, NoteUpdate
from app.note_store import NoteConflict, NoteNotFound, NoteStore, NoteValidationError


def create_notes_router(*, get_store, resolve_owner) -> APIRouter:
    router = APIRouter()
    instances: dict[str, NoteStore] = {}

    def note_store() -> NoteStore:
        db_path = get_store().db_path
        key = str(db_path)
        if key not in instances:
            instances[key] = NoteStore(db_path)
        return instances[key]

    def owner(x_client_id: str | None) -> str | None:
        return resolve_owner(x_client_id)

    @router.post('/tasks/{task_id}/notes', response_model=Note)
    def create_note(task_id: str, body: NoteCreate,
                    x_client_id: str | None = Header(default=None)):
        try:
            note, created = note_store().create(task_id, owner(x_client_id), body)
        except NoteNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NoteValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        except NoteConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if created:
            return Response(status_code=201, content=note.model_dump_json(), media_type='application/json')
        return note

    @router.get('/api/notes', response_model=NotePage)
    def list_notes(task_id: str | None = Query(default=None), q: str = Query(default=''),
                   cursor: str | None = Query(default=None), limit: int = Query(default=20),
                   x_client_id: str | None = Header(default=None)):
        try:
            return note_store().list(owner(x_client_id), task_id=task_id, q=q, cursor=cursor, limit=limit)
        except NoteValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get('/api/notes/{note_id}', response_model=Note)
    def get_note(note_id: str, x_client_id: str | None = Header(default=None)):
        try:
            return note_store().get(note_id, owner(x_client_id))
        except NoteNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.patch('/api/notes/{note_id}', response_model=Note)
    def patch_note(note_id: str, body: NoteUpdate,
                   x_client_id: str | None = Header(default=None)):
        try:
            return note_store().update(note_id, owner(x_client_id), body.revision, body.title, body.body)
        except NoteNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NoteConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.delete('/api/notes/{note_id}')
    def delete_note(note_id: str, revision: int = Query(..., ge=1),
                    x_client_id: str | None = Header(default=None)):
        try:
            note_store().delete(note_id, owner(x_client_id), revision)
        except NoteNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NoteConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(status_code=204)

    return router
