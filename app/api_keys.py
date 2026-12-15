"""Per-user personal API keys for MCP / CLI / external agent access.

Every authenticated user (both regular accounts and administrators) can create,
list, and revoke their own personal API keys (`vi_live_...`). Keys are stored
only as SHA-256 digests and displayed once at creation time.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.account_auth import (
    ACCOUNT_OWNER_PREFIX,
    Account,
    _check_origin,
    account_identity,
    account_owner,
    account_store,
    login_required,
    session_account,
)
from app.config import settings


API_KEY_PREFIX = "vi_live_"
MAX_ACTIVE_KEYS_PER_OWNER = 20
_TOUCH_INTERVAL_SECONDS = 60.0
_MAX_TOUCH_CACHE = 1024

router = APIRouter()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApiKeyRecord:
    key_id: str
    owner_key: str
    owner_username: str
    is_admin: bool
    name: str
    key_prefix: str
    created_at: str
    last_used_at: str | None = None
    revoked_at: str | None = None

    def to_account(self) -> Account | None:
        if self.is_admin:
            return Account(username=self.owner_username, user_id=None, is_admin=True)
        if self.owner_key.startswith(ACCOUNT_OWNER_PREFIX):
            user_id = self.owner_key[len(ACCOUNT_OWNER_PREFIX):]
            return Account(username=self.owner_username, user_id=user_id, is_admin=False)
        return None

    @property
    def local_client_id(self) -> str | None:
        if self.owner_key.startswith("client:"):
            return self.owner_key[len("client:"):] or None
        return None

    @property
    def task_owner_id(self) -> str | None:
        if self.is_admin:
            return f"{ACCOUNT_OWNER_PREFIX}admin:{self.owner_username}"
        if self.owner_key.startswith(ACCOUNT_OWNER_PREFIX):
            return self.owner_key
        return self.local_client_id

    @property
    def request_client_id(self) -> str | None:
        """Value safe to put into AnalyzeRequest.client_id (passes task_account_scope)."""
        if self.is_admin:
            return None
        if self.owner_key.startswith(ACCOUNT_OWNER_PREFIX):
            return self.owner_key
        return self.local_client_id

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "name": self.name,
            "key_prefix": self.key_prefix,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "revoked_at": self.revoked_at,
            "active": self.revoked_at is None,
        }


_current_api_key: ContextVar[ApiKeyRecord | None] = ContextVar("current_api_key", default=None)


def current_api_key() -> ApiKeyRecord | None:
    return _current_api_key.get()


def set_current_api_key(record: ApiKeyRecord | None):
    return _current_api_key.set(record)


def reset_current_api_key(token) -> None:
    _current_api_key.reset(token)


class ApiKeyStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._last_touch: OrderedDict[str, float] = OrderedDict()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_id TEXT PRIMARY KEY,
                    owner_key TEXT NOT NULL,
                    owner_username TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    revoked_at TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_keys_owner ON api_keys(owner_key, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash)"
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ApiKeyRecord:
        return ApiKeyRecord(
            key_id=str(row["key_id"]),
            owner_key=str(row["owner_key"]),
            owner_username=str(row["owner_username"]),
            is_admin=bool(row["is_admin"]),
            name=str(row["name"]),
            key_prefix=str(row["key_prefix"]),
            created_at=str(row["created_at"]),
            last_used_at=str(row["last_used_at"]) if row["last_used_at"] else None,
            revoked_at=str(row["revoked_at"]) if row["revoked_at"] else None,
        )

    def create(
        self,
        *,
        owner_key: str,
        owner_username: str,
        is_admin: bool,
        name: str,
    ) -> tuple[ApiKeyRecord, str]:
        clean_name = " ".join((name or "").split()).strip()[:64] or "MCP / Agent Key"
        now = _utc_now()
        key_id = secrets.token_hex(8)
        raw_token = API_KEY_PREFIX + secrets.token_urlsafe(24)
        key_prefix = raw_token[:14]
        digest = hash_api_key(raw_token)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            active_count = conn.execute(
                "SELECT COUNT(*) FROM api_keys WHERE owner_key = ? AND revoked_at IS NULL",
                (owner_key,),
            ).fetchone()[0]
            if active_count >= MAX_ACTIVE_KEYS_PER_OWNER:
                raise ValueError(f"每个账号最多同时保留 {MAX_ACTIVE_KEYS_PER_OWNER} 个有效 API Key，请先吊销不再使用的密钥。")
            conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, owner_key, owner_username, is_admin, name,
                    key_prefix, key_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key_id,
                    owner_key,
                    owner_username,
                    1 if is_admin else 0,
                    clean_name,
                    key_prefix,
                    digest,
                    now,
                ),
            )
        record = ApiKeyRecord(
            key_id=key_id,
            owner_key=owner_key,
            owner_username=owner_username,
            is_admin=is_admin,
            name=clean_name,
            key_prefix=key_prefix,
            created_at=now,
        )
        return record, raw_token

    def list_for_owner(self, owner_key: str, *, include_revoked: bool = True, limit: int = 50) -> list[ApiKeyRecord]:
        sql = "SELECT * FROM api_keys WHERE owner_key = ?"
        params: list[Any] = [owner_key]
        if not include_revoked:
            sql += " AND revoked_at IS NULL"
        sql += " ORDER BY CASE WHEN revoked_at IS NULL THEN 0 ELSE 1 END, created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def verify(self, raw_token: str, *, check_account_exists: bool = True) -> ApiKeyRecord | None:
        if not raw_token or not raw_token.startswith(API_KEY_PREFIX) or len(raw_token) < 24:
            return None
        digest = hash_api_key(raw_token)
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
        if row is None:
            return None
        record = self._row_to_record(row)
        # Strictly enforce auth-mode compatibility (fixes B1: keys minted in open/other modes
        # must NEVER remain valid after switching to shared-token or account-login protection).
        if login_required():
            if record.is_admin:
                if record.owner_username != settings.auth_username or record.owner_key != f"admin:{settings.auth_username}":
                    return None
            elif record.owner_key.startswith(ACCOUNT_OWNER_PREFIX):
                if check_account_exists:
                    user_id = record.owner_key[len(ACCOUNT_OWNER_PREFIX):]
                    user = account_store().by_id(user_id)
                    if not user:
                        return None
            else:
                return None
        elif settings.auth_token is not None:
            if record.owner_key != _shared_token_owner_key():
                return None
        else:
            # Open mode only accepts local/client-scoped keys.
            if not (record.owner_key.startswith("client:") or record.owner_key == "local:default"):
                return None
        self._touch_last_used(record.key_id)
        return record

    def _touch_last_used(self, key_id: str) -> None:
        now_mono = time.monotonic()
        with self._lock:
            last = self._last_touch.get(key_id)
            if last is not None and (now_mono - last) < _TOUCH_INTERVAL_SECONDS:
                return
            self._last_touch[key_id] = now_mono
            self._last_touch.move_to_end(key_id)
            while len(self._last_touch) > _MAX_TOUCH_CACHE:
                self._last_touch.popitem(last=False)
        now_iso = _utc_now()
        try:
            conn = sqlite3.connect(self.db_path, timeout=1.0)
            try:
                conn.execute("PRAGMA busy_timeout=1000")
                with conn:
                    conn.execute(
                        "UPDATE api_keys SET last_used_at = ? WHERE key_id = ? AND revoked_at IS NULL",
                        (now_iso, key_id),
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    def revoke(self, key_id: str, owner_key: str) -> bool:
        now = _utc_now()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND owner_key = ? AND revoked_at IS NULL",
                (now, key_id, owner_key),
            )
            return cur.rowcount > 0


@lru_cache(maxsize=8)
def _store_for(path: Path) -> ApiKeyStore:
    return ApiKeyStore(path)


def api_key_store() -> ApiKeyStore:
    return _store_for(settings.db_path.resolve())


def verify_api_key(raw_token: str) -> ApiKeyRecord | None:
    """Thread-safe entrypoint so first-time SQLite init + lookup run together off the event loop."""
    return api_key_store().verify(raw_token)


def _shared_token_owner_key() -> str:
    token = settings.auth_token or ""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return f"shared:token:{digest}"


def _resolve_management_owner(request: Request, x_client_id: str | None) -> tuple[str, str, bool]:
    """Return (owner_key, owner_username, is_admin) for managing API keys."""
    account = session_account(request)
    if account is not None:
        identity = account_identity(account)
        if account.is_admin:
            return f"admin:{account.username}", account.username, True
        assert identity is not None
        return identity, account.username, False
    if login_required():
        raise HTTPException(401, "请先登录账号后再管理 API Key。")
    if settings.auth_token is not None:
        return _shared_token_owner_key(), "shared-token", False
    # Local open mode (no login, no auth token): scope by browser client_id if present.
    client_id = (x_client_id or "").strip()
    if client_id.startswith(ACCOUNT_OWNER_PREFIX):
        raise HTTPException(403, "任务账号身份不能通过客户端指定。")
    if client_id:
        return f"client:{client_id}", "local", False
    return "local:default", "local", False


class CreateApiKeyRequest(BaseModel):
    name: str = Field(default="MCP / Agent Key", min_length=1, max_length=64)


@router.get("/api-keys")
def list_api_keys(
    request: Request,
    response: Response,
    x_client_id: str | None = Header(default=None),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if current_api_key() is not None:
        raise HTTPException(403, "请登录网页工作台管理 API Key。")
    owner_key, username, is_admin = _resolve_management_owner(request, x_client_id)
    records = api_key_store().list_for_owner(owner_key)
    auth_mode = "account" if login_required() else ("token" if settings.auth_token else "open")
    return {
        "items": [rec.to_public_dict() for rec in records],
        "active_count": sum(1 for rec in records if rec.revoked_at is None),
        "max_active_keys": MAX_ACTIVE_KEYS_PER_OWNER,
        "auth_mode": auth_mode,
        "owner": username,
        "is_admin": is_admin,
        "mcp_endpoint": str(request.base_url).rstrip("/") + "/mcp",
    }


@router.post("/api-keys", status_code=201)
def create_api_key(
    payload: CreateApiKeyRequest,
    request: Request,
    response: Response,
    x_client_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _check_origin(request)
    response.headers["Cache-Control"] = "no-store"
    if current_api_key() is not None:
        raise HTTPException(403, "请登录网页工作台创建或吊销 API Key。")
    owner_key, username, is_admin = _resolve_management_owner(request, x_client_id)
    try:
        record, raw_token = api_key_store().create(
            owner_key=owner_key,
            owner_username=username,
            is_admin=is_admin,
            name=payload.name,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "key": record.to_public_dict(),
        "token": raw_token,
        "mcp_endpoint": str(request.base_url).rstrip("/") + "/mcp",
    }


@router.delete("/api-keys/{key_id}")
def revoke_api_key(
    key_id: str,
    request: Request,
    response: Response,
    x_client_id: str | None = Header(default=None),
) -> dict[str, Any]:
    _check_origin(request)
    response.headers["Cache-Control"] = "no-store"
    if current_api_key() is not None:
        raise HTTPException(403, "请登录网页工作台创建或吊销 API Key。")
    owner_key, _, _ = _resolve_management_owner(request, x_client_id)
    revoked = api_key_store().revoke(key_id, owner_key)
    if not revoked:
        raise HTTPException(404, "API Key 不存在或已吊销。")
    return {"revoked": True, "key_id": key_id}
