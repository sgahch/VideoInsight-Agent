"""Account/platform-bound encrypted credentials in SQLite; never returned by APIs."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken


class CredentialError(Exception):
    pass


class CredentialConflict(CredentialError):
    pass


class LoginExpired(Exception):
    pass


_ANY_REVISION = object()
_METADATA_COLUMNS = {"verified": "REAL", "sync_pending": "INTEGER NOT NULL DEFAULT 0",
                     "managed": "INTEGER NOT NULL DEFAULT 0", "replicated_at": "REAL"}


class CredentialStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS platform_credentials(
                owner TEXT NOT NULL,platform TEXT NOT NULL,encrypted BLOB,status TEXT NOT NULL,
                expires REAL,updated REAL NOT NULL,revision TEXT NOT NULL,verified REAL,
                sync_pending INTEGER NOT NULL DEFAULT 0, managed INTEGER NOT NULL DEFAULT 0,
                replicated_at REAL,PRIMARY KEY(owner,platform))""")
            if not _METADATA_COLUMNS.keys() <= self._columns(db):
                db.execute("BEGIN IMMEDIATE")
                columns = self._columns(db)
                for name, sql_type in _METADATA_COLUMNS.items():
                    if name not in columns:
                        db.execute(f"ALTER TABLE platform_credentials ADD COLUMN {name} {sql_type}")

    @staticmethod
    def _columns(db):
        return {row["name"] for row in db.execute("PRAGMA table_info(platform_credentials)")}

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _cipher(self, create=False):
        directory = self.path.parent / "secrets"
        path = directory / (self.path.stem + "-platform-credentials.key")
        if path.is_symlink() or directory.is_symlink():
            raise CredentialError("授权加密密钥路径无效。")
        if create and not path.exists():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix="credential-key-", dir=directory)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(Fernet.generate_key())
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    pass
            finally:
                Path(temporary).unlink(missing_ok=True)
        try:
            return Fernet(path.read_bytes())
        except (OSError, ValueError):
            raise CredentialError("授权密钥不可用，请恢复私有密钥或重新授权。") from None

    @staticmethod
    def _select(db, owner, platform):
        row = db.execute("SELECT * FROM platform_credentials WHERE owner=? AND platform=?", (owner, platform)).fetchone()
        return dict(row) if row else None

    def _row(self, owner, platform):
        with self.connect() as db:
            return self._select(db, owner, platform)

    def public(self, owner, platform):
        row = self._row(owner, platform)
        return self._public(row)

    @staticmethod
    def _public(row):
        if not row:
            return {"stored": False, "status": "missing", "expires_at": None, "revision": None,
                    "verified_at": None, "sync_pending": False, "managed": False, "replicated_at": None}
        status = row["status"]
        if status in {"active", "pending_sync"} and row["expires"] is not None and row["expires"] <= time.time():
            status = "expired"
        return {"stored": True, "status": status, "expires_at": row["expires"], "updated_at": row["updated"],
                "revision": row["revision"], "verified_at": row["verified"], "sync_pending": bool(row["sync_pending"]),
                "managed": bool(row["managed"]), "replicated_at": row["replicated_at"]}

    def load(self, owner, platform):
        row = self._row(owner, platform)
        meta = self._public(row)
        if meta["status"] not in {"active", "pending_sync"}:
            return None
        try:
            value = json.loads(self._cipher().decrypt(row["encrypted"]))
            if value["owner"] != owner or value["platform"] != platform:
                raise ValueError()
            return {**meta, "content": value["content"], "saved_at": value.get("saved_at")}
        except (InvalidToken, ValueError, TypeError, KeyError):
            raise CredentialError("数据库授权无法解密，请重新授权。") from None

    def _encrypt(self, owner, platform, content, timestamp):
        return self._cipher(create=True).encrypt(json.dumps({
            "owner": owner, "platform": platform, "content": content, "saved_at": timestamp,
        }).encode())

    @staticmethod
    def _write(db, owner, platform, encrypted, *, status, expires_at, updated_at, revision,
               verified_at=None, sync_pending=False, managed=False, replicated_at=None):
        db.execute("""INSERT INTO platform_credentials
            (owner,platform,encrypted,status,expires,updated,revision,verified,sync_pending,managed,replicated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,platform) DO UPDATE SET
            encrypted=excluded.encrypted,status=excluded.status,expires=excluded.expires,updated=excluded.updated,
            revision=excluded.revision,verified=excluded.verified,sync_pending=excluded.sync_pending,
            managed=excluded.managed,replicated_at=excluded.replicated_at""",
                   (owner, platform, encrypted, status, expires_at, updated_at, revision,
                    verified_at, sync_pending, managed, replicated_at))

    @staticmethod
    def _require_revision(previous, expected, managed):
        if expected is not _ANY_REVISION and (previous or {}).get("revision") != expected:
            raise CredentialConflict("授权已在另一处更新，请刷新后重试。")
        if not managed and previous and previous["managed"]:
            raise CredentialConflict("请在平台 Cookies 授权页管理此授权。")

    @staticmethod
    def _next_timestamp(previous):
        now = time.time()
        return max(now, math.nextafter(previous["updated"], math.inf)) if previous else now

    def save(self, owner, platform, content, *, expires_at=None, status="active", verified_at=None,
             sync_pending=False, expected_revision=_ANY_REVISION, protect_replica=False):
        if status not in {"active", "pending_sync"}:
            raise ValueError("Invalid credential state")
        managed = verified_at is not None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._select(db, owner, platform)
            self._require_revision(previous, expected_revision, managed and not protect_replica)
            stamped = self._next_timestamp(previous)
            self._write(db, owner, platform, self._encrypt(owner, platform, content, stamped),
                        status=status, expires_at=expires_at, updated_at=stamped, revision=uuid4().hex,
                        verified_at=verified_at, sync_pending=sync_pending, managed=managed)
            return self._public(self._select(db, owner, platform))

    def apply_replica(self, owner, platform, *, content, expires_at, verified_at, revision, updated_at, status):
        if status not in {"active", "expired", "revoked"} or (status == "active" and not content):
            raise ValueError("Invalid replicated credential")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._select(db, owner, platform)
            if previous and previous["replicated_at"] is not None:
                if previous["revision"] == revision:
                    return self._public(previous)
                if previous["replicated_at"] >= updated_at:
                    raise CredentialConflict("评论服务已收到更新的授权版本。")
            encrypted = self._encrypt(owner, platform, content, updated_at) if status == "active" else None
            self._write(db, owner, platform, encrypted, status=status, expires_at=expires_at,
                        updated_at=updated_at, revision=revision, verified_at=verified_at, managed=True,
                        replicated_at=updated_at)
            return self._public(self._select(db, owner, platform))

    def expire(self, owner, platform, *, revision=None):
        with self.connect() as db:
            return bool(db.execute("UPDATE platform_credentials SET status='expired',updated=? WHERE owner=? AND platform=?" +
                (" AND revision=?" if revision is not None else ""),
                (time.time(), owner, platform, *([revision] if revision is not None else []))).rowcount)

    def set_status(self, owner, platform, status, revision):
        if status not in {"active", "pending_sync"}:
            raise ValueError("Invalid credential state")
        with self.connect() as db:
            return bool(db.execute("UPDATE platform_credentials SET status=?,updated=? WHERE owner=? AND platform=? AND revision=? AND managed=0",
                (status, time.time(), owner, platform, revision)).rowcount)

    def finish_sync(self, owner, platform, revision):
        with self.connect() as db:
            return bool(db.execute("""UPDATE platform_credentials SET sync_pending=0,
                status=CASE WHEN status='pending_sync' THEN 'active' ELSE status END
                WHERE owner=? AND platform=? AND revision=? AND managed=1""",
                (owner, platform, revision)).rowcount)

    def revoke(self, owner, platform, *, managed=False, sync_pending=False, protect_replica=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._select(db, owner, platform)
            self._require_revision(previous, _ANY_REVISION, managed and not protect_replica)
            self._write(db, owner, platform, None, status="revoked", expires_at=None,
                        updated_at=self._next_timestamp(previous), revision=uuid4().hex,
                        sync_pending=sync_pending, managed=managed)
            return self._public(self._select(db, owner, platform))


def service_owner(owner: str) -> str:
    # Match the existing service's account-vs-administrator credential boundary.
    from crawler_service.cookie_storage import cookie_path
    cookie_path(Path("."), "dy", owner)  # validates account IDs, without any I/O
    return owner if owner.startswith("account:") else ""


def cookie_expiry(cookies: list[dict]) -> float | None:
    expiries = []
    for item in cookies:
        if not isinstance(item, dict):
            continue
        if item.get("name") not in {"sessionid", "sid_guard", "sid_tt"}:
            continue
        try:
            value = float(item.get("expires", item.get("expirationDate", -1)))
            if math.isfinite(value) and value > 0:
                expiries.append(value)
        except (TypeError, ValueError):
            continue
    return min(expiries) if expiries else None
