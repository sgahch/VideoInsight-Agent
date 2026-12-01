import time
import sqlite3

import pytest

from crawler_service.credentials import CredentialStore, CredentialError


def test_db_credentials_are_encrypted_bound_to_owner_and_survive_restart(tmp_path):
    path = tmp_path / "comments.db"
    store = CredentialStore(path)
    store.save("account:a", "dy", "sessionid=synthetic=a", expires_at=time.time() + 3600)
    assert CredentialStore(path).load("account:a", "dy")["content"] == "sessionid=synthetic=a"
    assert store.load("account:b", "dy") is None
    assert b"synthetic" not in path.read_bytes()
    assert b"sessionid" not in path.read_bytes()
    assert store.public("account:a", "dy")["status"] == "active"
    assert "content" not in store.public("account:a", "dy")


def test_expiry_revocation_and_generation_guard_never_restore_old_authorization(tmp_path):
    store = CredentialStore(tmp_path / "comments.db")
    old = store.save("a", "dy", "sessionid=old", expires_at=time.time() - 1)
    assert store.load("a", "dy") is None
    assert store.public("a", "dy")["status"] == "expired"
    new = store.save("a", "dy", "sessionid=new")
    assert not store.expire("a", "dy", revision=old["revision"])
    assert store.load("a", "dy")["content"] == "sessionid=new"
    store.revoke("a", "dy")
    assert store.load("a", "dy") is None
    assert store.public("a", "dy")["stored"]
    assert store.public("a", "dy")["status"] == "revoked"


def test_swapping_encrypted_rows_between_accounts_is_rejected(tmp_path):
    path = tmp_path / "comments.db"
    store = CredentialStore(path)
    store.save("a", "dy", "sessionid=alice")
    store.save("b", "dy", "sessionid=bob")
    with sqlite3.connect(path) as db:
        db.execute("UPDATE platform_credentials SET encrypted=(SELECT encrypted FROM platform_credentials WHERE owner='a') WHERE owner='b'")
    with pytest.raises(CredentialError):
        store.load("b", "dy")


def test_load_uses_one_snapshot_for_ciphertext_status_and_revision(tmp_path, monkeypatch):
    store = CredentialStore(tmp_path/"test.db")
    old = store.save("a", "dy", "sessionid=old")
    first = store._row("a", "dy")
    store.save("a", "dy", "sessionid=new")
    second = store._row("a", "dy")
    rows = iter([first, second])
    monkeypatch.setattr(store, "_row", lambda *a: next(rows))
    loaded = store.load("a", "dy")
    assert loaded["content"] == "sessionid=old"
    assert loaded["revision"] == old["revision"]
