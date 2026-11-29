"""阅读位置路由：GET/PUT /tasks/{task_id}/reading-position，归属与版本校验走 store 事务。"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Response

from app.reading_store import (
    ReadingPositionStore,
    ReadingTaskNotFound,
    ReadingValidationError,
    ReadingVersionConflict,
)
from app.schemas import ReadingPosition, ReadingPositionWrite


def create_reading_router(*, get_store, resolve_owner) -> APIRouter:
    router = APIRouter()
    instances: dict[str, ReadingPositionStore] = {}

    def position_store() -> ReadingPositionStore:
        db_path = get_store().db_path
        key = str(db_path)
        if key not in instances:
            instances[key] = ReadingPositionStore(db_path)
        return instances[key]

    def owner(x_client_id: str | None) -> str | None:
        return resolve_owner(x_client_id)

    @router.get('/tasks/{task_id}/reading-position', response_model=ReadingPosition)
    def get_position(task_id: str, x_client_id: str | None = Header(default=None)):
        try:
            position = position_store().get(task_id, owner(x_client_id))
        except ReadingTaskNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        if position is None:
            return Response(status_code=204)
        return position

    @router.put('/tasks/{task_id}/reading-position', response_model=ReadingPosition)
    def put_position(task_id: str, body: ReadingPositionWrite,
                     x_client_id: str | None = Header(default=None)):
        try:
            return position_store().put(task_id, owner(x_client_id),
                                        body.document_version, body.block_id,
                                        body.seconds, body.tab)
        except ReadingTaskNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except ReadingVersionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ReadingValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    return router
