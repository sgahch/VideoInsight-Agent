from __future__ import annotations

import json
import socket
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import account_auth, api_keys, main as main_module, mcp_server, security, url_safety, workflow
from app.config import Settings
from app.schemas import (
    AnalysisMode,
    AnalysisResult,
    AnalyzeRequest,
    MediaInfo,
    TaskStatus,
    TranscriptSegment,
)
from app.task_queue import TaskQueue
from app.task_store import SQLiteTaskStore


@pytest.fixture()
def mcp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "videoinsight.db"
    config = Settings(
        mock_mode=True,
        auth_token=None,
        auth_username="admin",
        auth_password_hash=account_auth.hash_password("AdminPass123!"),
        auth_session_secret="test-session-secret-0123456789abcdef",
        tmp_dir=tmp_path / "tmp",
        media_dir=tmp_path / "media",
        results_dir=tmp_path / "results",
        db_path=db_path,
    )
    config.ensure_dirs()
    for module in (main_module, security, account_auth, api_keys, mcp_server, workflow):
        monkeypatch.setattr(module, "settings", config)

    # Deterministic DNS stub: official supported platforms resolve to a public IP,
    # while internal/unrecognized hosts remain non-public so real SSRF checks run.
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        ip = "93.184.216.34" if host in {"www.bilibili.com", "b23.tv", "www.douyin.com", "www.youtube.com"} else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 443)))]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", _fake_getaddrinfo)

    account_auth._store.cache_clear()
    api_keys._store_for.cache_clear()

    store = SQLiteTaskStore(db_path)
    queue = TaskQueue(max_workers=2, core_workers=1, queue_capacity=16)
    monkeypatch.setattr(main_module, "task_store", store)
    monkeypatch.setattr(main_module, "task_queue", queue)

    # Create regular verified users through the real account_store registration path.
    user_store = account_auth.account_store()
    now_ts = int(datetime.now(timezone.utc).timestamp())
    user_store.reserve_code("alice@example.com", "dig-alice", "gen-a", [], now_ts)
    user = user_store.register("alice@example.com", "dig-alice", "AlicePass123!", account_auth.hash_password, now_ts)
    user_store.reserve_code("bob@example.com", "dig-bob", "gen-b", [], now_ts)
    user_b = user_store.register("bob@example.com", "dig-bob", "BobPass123!", account_auth.hash_password, now_ts)
    assert user is not None and user_b is not None

    # Create personal API keys for admin, Alice, and Bob.
    kstore = api_keys.api_key_store()
    admin_rec, admin_token = kstore.create(
        owner_key="admin:admin",
        owner_username="admin",
        is_admin=True,
        name="Admin Codex",
    )
    alice_rec, alice_token = kstore.create(
        owner_key=f"account:{user['user_id']}",
        owner_username="alice@example.com",
        is_admin=False,
        name="Alice Codex",
    )
    bob_rec, bob_token = kstore.create(
        owner_key=f"account:{user_b['user_id']}",
        owner_username="bob@example.com",
        is_admin=False,
        name="Bob Codex",
    )

    try:
        with TestClient(main_module.app) as client:
            yield {
                "client": client,
                "store": store,
                "queue": queue,
                "kstore": kstore,
                "admin": {"record": admin_rec, "token": admin_token, "owner_id": admin_rec.task_owner_id},
                "alice": {"record": alice_rec, "token": alice_token, "owner_id": alice_rec.task_owner_id, "user": user},
                "bob": {"record": bob_rec, "token": bob_token, "owner_id": bob_rec.task_owner_id, "user": user_b},
            }
    finally:
        queue.shutdown(wait=False)
        account_auth._store.cache_clear()
        api_keys._store_for.cache_clear()


def _mcp_call(client: TestClient, token: str | None, method: str, params: dict | None = None, *, headers: dict | None = None):
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=hdrs)


def _seed_completed_task(
    store: SQLiteTaskStore,
    *,
    owner_id: str,
    url: str,
    title: str = "测试视频",
    transcript: str = "",
    segments: list[TranscriptSegment] | None = None,
    has_timestamps: bool = True,
    source_kind: str = "video",
) -> str:
    req = AnalyzeRequest(
        url=url,
        mode=AnalysisMode.transcript,
        with_comments=False,
        client_id=owner_id if not owner_id.startswith("account:admin:") else None,
    )
    task = store.create(req, owner_id=owner_id)
    segs = segments if segments is not None else [
        TranscriptSegment(start=0.0, end=5.2, text="第一段讨论 RAG 检索架构。"),
        TranscriptSegment(start=5.2, end=12.8, text="第二段比较向量数据库 Qdrant 和 Milvus 的选型。"),
        TranscriptSegment(start=12.8, end=20.0, text="第三段总结工程落地的成本与缓存策略。"),
    ]
    plain = transcript or "\n".join(s.text for s in segs)
    result = AnalysisResult(
        mode=AnalysisMode.transcript,
        media=MediaInfo(
            title=title,
            author="Ynchen",
            duration=120.0,
            source_url=url,
            source_kind=source_kind,
        ),
        transcript=plain,
        segments=segs,
        output=plain,
        title=title,
        diagnostics={"asr_timestamps": has_timestamps, "transcript_source": "native_subtitles"},
    )
    store.set_succeeded(task.task_id, result)
    return task.task_id


def test_api_key_management_and_auth_boundaries(mcp_env):
    client: TestClient = mcp_env["client"]
    alice_token = mcp_env["alice"]["token"]
    alice_user = mcp_env["alice"]["user"]

    # Unauthenticated /mcp returns 401 with WWW-Authenticate Bearer header.
    r = _mcp_call(client, None, "initialize", {"protocolVersion": "2025-03-26"})
    assert r.status_code == 401
    assert "Bearer" in r.headers.get("www-authenticate", "")

    # Bogus vi_live_ key rejected with 401.
    r = _mcp_call(client, "vi_live_invalidtoken0000000000000000", "initialize", {"protocolVersion": "2025-03-26"})
    assert r.status_code == 401

    # API key cannot create or delete other API keys (prevents escalation).
    r = client.post("/api-keys", json={"name": "Backdoor"}, headers={"Authorization": f"Bearer {alice_token}"})
    assert r.status_code == 403

    # Non-admin API key is blocked from admin browser cookie routes.
    r = client.get("/cookies/browser/status", headers={"Authorization": f"Bearer {alice_token}"})
    assert r.status_code == 403

    # Regular user logs in via session cookie and manages their own API keys.
    session_cookie = account_auth.create_user_session(alice_user)
    client.cookies.set(account_auth.SESSION_COOKIE_NAME, session_cookie)
    listed = client.get("/api-keys")
    assert listed.status_code == 200
    assert listed.json()["active_count"] == 1
    assert "key_hash" not in json.dumps(listed.json())

    created = client.post("/api-keys", json={"name": "Laptop Cursor"})
    assert created.status_code == 201
    new_key = created.json()["token"]
    new_key_id = created.json()["key"]["key_id"]
    assert new_key.startswith("vi_live_")

    # New key works on /mcp immediately (even using X-API-Key header).
    ok = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"X-API-Key": new_key},
    )
    assert ok.status_code == 200
    assert ok.json()["result"] == {}

    # Revoking the key immediately invalidates it on /mcp (even while browser session cookie is still set!).
    rev = client.delete(f"/api-keys/{new_key_id}")
    assert rev.status_code == 200
    denied = _mcp_call(client, new_key, "ping")
    assert denied.status_code == 401

    # Alice cannot revoke Bob's key.
    bob_key_id = mcp_env["bob"]["record"].key_id
    r_other = client.delete(f"/api-keys/{bob_key_id}")
    assert r_other.status_code == 404


def test_mcp_protocol_lifecycle_and_http_methods(mcp_env):
    client: TestClient = mcp_env["client"]
    token = mcp_env["alice"]["token"]

    # GET /mcp -> 405 per Streamable HTTP spec; DELETE /mcp -> 204.
    assert client.get("/mcp", headers={"Authorization": f"Bearer {token}"}).status_code == 405
    assert client.delete("/mcp", headers={"Authorization": f"Bearer {token}"}).status_code == 204

    # initialize returns protocolVersion and serverInfo (stateless Streamable HTTP).
    init = _mcp_call(client, token, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
    assert init.status_code == 200
    body = init.json()["result"]
    assert body["protocolVersion"] == "2025-03-26"
    assert body["serverInfo"]["name"] == "videoinsight-mcp"

    # Cross-site Origin is rejected with 403 on POST/GET/DELETE (M1), non-JSON returns 415.
    for method_fn in (
        lambda: client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"}),
        lambda: client.get("/mcp", headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"}),
        lambda: client.delete("/mcp", headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"}),
    ):
        assert method_fn().status_code == 403
    assert client.post("/mcp", content='{"jsonrpc":"2.0","id":1,"method":"ping"}', headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"}).status_code == 415

    # Notification returns 202 Accepted with empty body.
    notif = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert notif.status_code == 202

    # tools/list exposes exactly the 4 documented tools.
    tools_resp = _mcp_call(client, token, "tools/list", {})
    assert tools_resp.status_code == 200
    tool_names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
    assert tool_names == [
        "videoinsight_transcribe_video",
        "videoinsight_get_task",
        "videoinsight_search_transcript",
        "videoinsight_list_tasks",
    ]

    # Batch JSON-RPC request works cleanly.
    batch = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 11, "method": "resources/list"},
        ],
        headers={"Authorization": f"Bearer {token}"},
    )
    assert batch.status_code == 200
    assert len(batch.json()) == 2
    assert batch.json()[0]["id"] == 10
    assert batch.json()[1]["result"] == {"resources": []}


def test_mcp_ssrf_and_owner_cache_isolation(mcp_env):
    client: TestClient = mcp_env["client"]
    store: SQLiteTaskStore = mcp_env["store"]
    admin_token = mcp_env["admin"]["token"]
    alice_token = mcp_env["alice"]["token"]
    bob_token = mcp_env["bob"]["token"]
    alice_owner = mcp_env["alice"]["owner_id"]

    # SSRF / unsafe URLs rejected unconditionally even for admin API key.
    for bad_url in [
        "http://127.0.0.1:8000/health",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "upload://secret.mp4",
        "https://evil.internal.example/video",
    ]:
        r = _mcp_call(
            client,
            admin_token,
            "tools/call",
            {"name": "videoinsight_transcribe_video", "arguments": {"url": bad_url}},
        )
        assert r.status_code == 200
        res = r.json()["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["error"]["code"] == "INVALID_URL"

    # Seed Alice's completed task for a Bilibili video.
    bili_url = "https://www.bilibili.com/video/BV1xx411c7mD"
    alice_task_id = _seed_completed_task(store, owner_id=alice_owner, url=bili_url, title="RAG 架构实战")

    # Alice calling transcribe_video with messy share text hits her own cache immediately.
    hit = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {
            "name": "videoinsight_transcribe_video",
            "arguments": {"url": f"快来看这个超赞视频【RAG】 {bili_url}?spm_id_from=333.999", "wait_seconds": 0},
        },
    )
    assert hit.status_code == 200
    hres = hit.json()["result"]
    assert hres["isError"] is False, hres
    payload = hres["structuredContent"]
    assert payload["status"] == "succeeded"
    assert payload["task_id"] == alice_task_id
    assert payload["provenance"]["cache_hit"] is True
    assert payload["data_trust"] == "untrusted_external_content"

    # Bob CANNOT read Alice's task even if Bob tries to spoof X-Client-Id.
    bob_get = _mcp_call(
        client,
        bob_token,
        "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": alice_task_id, "wait_seconds": 0}},
        headers={"X-Client-Id": alice_owner},
    )
    assert bob_get.status_code == 200
    assert bob_get.json()["result"]["isError"] is True
    assert bob_get.json()["result"]["structuredContent"]["error"]["code"] == "TASK_NOT_FOUND"

    # Bob submitting the same URL does NOT hit Alice's cached task.
    bob_sub = _mcp_call(
        client,
        bob_token,
        "tools/call",
        {"name": "videoinsight_transcribe_video", "arguments": {"url": bili_url, "wait_seconds": 5}},
    )
    assert bob_sub.status_code == 200
    bob_payload = bob_sub.json()["result"]["structuredContent"]
    assert bob_payload["task_id"] != alice_task_id
    # Verify forced transcript-only & no comments.
    bob_task = store.get(bob_payload["task_id"])
    assert bob_task is not None
    assert bob_task.request.mode == AnalysisMode.transcript
    assert bob_task.request.with_comments is False
    assert bob_task.owner_id == mcp_env["bob"]["owner_id"]


def test_mcp_pagination_time_slice_timestamps_and_search(mcp_env):
    client: TestClient = mcp_env["client"]
    store: SQLiteTaskStore = mcp_env["store"]
    alice_token = mcp_env["alice"]["token"]
    alice_owner = mcp_env["alice"]["owner_id"]

    # 1. Build a long 18,000+ char transcript and verify lossless cursor pagination.
    paragraphs = [f"第 {i} 段：这里详细讨论了视频转写架构与向量数据库索引优化方案，保留完整细节。" for i in range(1, 451)]
    full_text = "\n\n".join(paragraphs)
    long_segs = [
        TranscriptSegment(start=float(i * 10), end=float((i + 1) * 10), text=f"片段 {i + 1} 内容，关键词 Qdrant 索引优化。")
        for i in range(40)
    ]
    long_task_id = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV199411c7mZ",
        title="两小时长视频",
        transcript=full_text,
        segments=long_segs,
        has_timestamps=True,
    )

    reconstructed = []
    cursor = None
    pages = 0
    while True:
        args = {"task_id": long_task_id, "format": "text", "max_chars": 4000, "wait_seconds": 0}
        if cursor:
            args["cursor"] = cursor
        r = _mcp_call(client, alice_token, "tools/call", {"name": "videoinsight_get_task", "arguments": args})
        res = r.json()["result"]["structuredContent"]
        assert res["status"] == "succeeded"
        reconstructed.append(res["result"]["text"])
        cursor = res["result"]["next_cursor"]
        pages += 1
        assert pages <= 20
        if not cursor:
            break
    assert "".join(reconstructed) == full_text
    assert pages >= 4

    # 2. Segments & SRT pagination never split a cue mid-entry.
    seg_resp = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": long_task_id, "format": "srt", "max_chars": 1000, "wait_seconds": 0}},
    ).json()["result"]["structuredContent"]
    assert seg_resp["result"]["format"] == "srt"
    assert "-->" in seg_resp["result"]["text"]
    assert seg_resp["result"]["next_cursor"] is not None

    # 3. Time-range slice returns only overlapping segments.
    sliced = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {
            "name": "videoinsight_get_task",
            "arguments": {"task_id": long_task_id, "format": "segments", "start_seconds": 25, "end_seconds": 55, "wait_seconds": 0},
        },
    ).json()["result"]["structuredContent"]
    segs_out = sliced["result"]["segments"]
    assert len(segs_out) > 0
    assert all(s["end"] >= 25 and s["start"] <= 55 for s in segs_out)

    # Rejects cursor + start_seconds together.
    bad_combo = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {
            "name": "videoinsight_get_task",
            "arguments": {"task_id": long_task_id, "cursor": seg_resp["result"]["next_cursor"], "start_seconds": 10},
        },
    ).json()["result"]
    assert bad_combo["isError"] is True
    assert bad_combo["structuredContent"]["error"]["code"] == "INVALID_PARAMS"

    # 4. Search transcript returns timestamped excerpts.
    search = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_search_transcript", "arguments": {"task_id": long_task_id, "query": "Qdrant", "limit": 3}},
    ).json()["result"]["structuredContent"]
    assert search["status"] == "succeeded"
    assert len(search["matches"]) == 3
    assert search["has_more"] is True
    assert "start" in search["matches"][0]

    # 5. Timestamp integrity: SenseVoiceSmall task (asr_timestamps=False) MUST reject segments/srt/vtt cleanly.
    plain_task_id = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV188411c7mA",
        title="无时间戳任务",
        transcript="这是一段纯文本逐字稿，没有时间戳。",
        segments=[],
        has_timestamps=False,
    )
    no_ts = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": plain_task_id, "format": "srt", "wait_seconds": 0}},
    ).json()["result"]
    assert no_ts["isError"] is True
    assert no_ts["structuredContent"]["error"]["code"] == "TIMESTAMPS_UNAVAILABLE"

    # Plain text format still succeeds for no-timestamp task.
    plain_ok = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": plain_task_id, "format": "text", "wait_seconds": 0}},
    ).json()["result"]
    assert plain_ok["isError"] is False
    assert plain_ok["structuredContent"]["provenance"]["has_timestamps"] is False

    # 6. list_tasks returns Alice's own tasks only.
    listed = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_list_tasks", "arguments": {"limit": 10, "status": "succeeded"}},
    ).json()["result"]["structuredContent"]
    ids = {item["task_id"] for item in listed["items"]}
    assert long_task_id in ids and plain_task_id in ids

    # 7. Idempotency key deduplicates submissions.
    idem = str(uuid.uuid4())
    url_new = "https://www.bilibili.com/video/BV177411c7mB"
    r1 = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_transcribe_video", "arguments": {"url": url_new, "wait_seconds": 0, "idempotency_key": idem}},
    ).json()["result"]["structuredContent"]
    r2 = _mcp_call(
        client,
        alice_token,
        "tools/call",
        {"name": "videoinsight_transcribe_video", "arguments": {"url": url_new, "wait_seconds": 0, "idempotency_key": idem}},
    ).json()["result"]["structuredContent"]
    assert r1["task_id"] == r2["task_id"]

    # 8. Downloadable integration templates work when authenticated.
    for path, marker in [
        ("/integrations/mcp/skill.md", "videoinsight_transcribe_video"),
        ("/integrations/mcp/stdio.py", "VIDEOINSIGHT_MCP_URL"),
        ("/integrations/mcp/cli.py", "VideoInsight MCP CLI"),
    ]:
        dl = client.get(path, headers={"Authorization": f"Bearer {alice_token}"})
        assert dl.status_code == 200
        assert marker in dl.text


def test_codex_review_regressions(mcp_env, monkeypatch: pytest.MonkeyPatch):
    """Covers B1, B2, M4, M5, M6, M8, m2, m3 from T-20261215-mcp-review."""
    client: TestClient = mcp_env["client"]
    store: SQLiteTaskStore = mcp_env["store"]
    alice_token = mcp_env["alice"]["token"]
    alice_owner = mcp_env["alice"]["owner_id"]
    admin_owner = mcp_env["admin"]["owner_id"]

    # B2: Admin browser session + Alice's API key on non-MCP route (/tasks) MUST run strictly as Alice.
    _seed_completed_task(store, owner_id=admin_owner, url="https://www.bilibili.com/video/BV111411c7mA", title="管理员私密任务")
    alice_tid = _seed_completed_task(store, owner_id=alice_owner, url="https://www.bilibili.com/video/BV122411c7mB", title="Alice 任务")
    client.cookies.set(account_auth.SESSION_COOKIE_NAME, account_auth.create_session())
    tasks_resp = client.get("/tasks", headers={"Authorization": f"Bearer {alice_token}"})
    assert tasks_resp.status_code == 200
    returned_ids = {t["task_id"] for t in tasks_resp.json()}
    assert alice_tid in returned_ids
    assert len(returned_ids) == 1
    client.cookies.clear()

    # B1: Open-mode API key MUST fail with 401 once shared auth_token is enabled; rotating auth_token invalidates old shared keys.
    open_rec, open_token = mcp_env["kstore"].create(
        owner_key="local:default", owner_username="local", is_admin=False, name="Open Mode Key"
    )
    from dataclasses import replace
    shared_cfg = replace(mcp_server.settings, auth_password_hash=None, auth_token="shared-secret-v1")
    for mod in (main_module, security, account_auth, api_keys, mcp_server, workflow):
        monkeypatch.setattr(mod, "settings", shared_cfg)
    assert _mcp_call(client, open_token, "ping").status_code == 401

    # Mint key in shared-token v1 mode, verify it works, then rotate token to v2 -> old key rejected.
    shared_create = client.post("/api-keys", json={"name": "Shared v1"}, headers={"Authorization": "Bearer shared-secret-v1"})
    assert shared_create.status_code == 201
    shared_key_v1 = shared_create.json()["token"]
    assert _mcp_call(client, shared_key_v1, "ping").status_code == 200
    shared_cfg_v2 = replace(shared_cfg, auth_token="shared-secret-v2")
    for mod in (main_module, security, account_auth, api_keys, mcp_server, workflow):
        monkeypatch.setattr(mod, "settings", shared_cfg_v2)
    assert _mcp_call(client, shared_key_v1, "ping").status_code == 401

    # Restore account-mode config for remaining assertions.
    acct_cfg = replace(shared_cfg, auth_token=None, auth_password_hash=account_auth.hash_password("AdminPass123!"))
    for mod in (main_module, security, account_auth, api_keys, mcp_server, workflow):
        monkeypatch.setattr(mod, "settings", acct_cfg)

    # M4: Long single segment (900 chars) with max_chars=500 must NOT lose its tail.
    long_body = "甲" * 850 + "TAIL_MARKER_999"
    m4_tid = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV133411c7mC",
        title="超长单段",
        transcript=long_body,
        segments=[TranscriptSegment(start=0.0, end=15.0, text=long_body)],
        has_timestamps=True,
    )
    m4_res = _mcp_call(
        client, alice_token, "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": m4_tid, "format": "segments", "max_chars": 500, "wait_seconds": 0}},
    ).json()["result"]["structuredContent"]
    assert m4_res["result"]["segments"][0]["text"] == long_body
    assert m4_res["result"]["truncated"] is False

    # M5 & m2: Time-range slice with max_chars=500 paginates losslessly via signed cursor; tampered cursor returns INVALID_CURSOR.
    slice_segs = [TranscriptSegment(start=float(i * 5), end=float((i + 1) * 5), text=f"时间段{i:02d}_" + "内容" * 45) for i in range(15)]
    m5_tid = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV144411c7mD",
        title="时间切片分页",
        transcript="\n".join(s.text for s in slice_segs),
        segments=slice_segs,
        has_timestamps=True,
    )
    collected = []
    cur = None
    first = True
    while True:
        args = {"task_id": m5_tid, "format": "text", "max_chars": 500, "wait_seconds": 0}
        if first:
            args["start_seconds"] = 10
            args["end_seconds"] = 55
            first = False
        else:
            args["cursor"] = cur
        res = _mcp_call(client, alice_token, "tools/call", {"name": "videoinsight_get_task", "arguments": args}).json()["result"]["structuredContent"]
        collected.append(res["result"]["text"])
        cur = res["result"]["next_cursor"]
        if not cur:
            break
    expected_slice = "\n".join(s.text for s in slice_segs if s.end >= 10 and s.start <= 55)
    assert "".join(collected) == expected_slice
    assert len(collected) >= 2

    tampered = _mcp_call(
        client, alice_token, "tools/call",
        {"name": "videoinsight_get_task", "arguments": {"task_id": m5_tid, "format": "text", "cursor": "eyJwIjp7fSwic2lnIjoiMDAwMCJ9", "wait_seconds": 0}},
    ).json()["result"]
    assert tampered["isError"] is True
    assert tampered["structuredContent"]["error"]["code"] == "INVALID_CURSOR"

    # M6: Real mode (mock_mode=False) MUST NOT return cached mock_mode=True tasks.
    mock_url = "https://www.bilibili.com/video/BV155411c7mE"
    mock_req = AnalyzeRequest(url=mock_url, mode=AnalysisMode.transcript, with_comments=False, client_id=alice_owner)
    mock_task = store.create(mock_req, owner_id=alice_owner)
    store.set_succeeded(mock_task.task_id, AnalysisResult(
        mode=AnalysisMode.transcript,
        media=MediaInfo(title="Mock视频", source_url=mock_url),
        transcript="这是历史 Mock 数据",
        segments=[TranscriptSegment(start=0.0, end=5.0, text="这是历史 Mock 数据")],
        output="这是历史 Mock 数据",
        diagnostics={"mock_mode": True, "asr_timestamps": True},
    ))
    real_cfg = replace(acct_cfg, mock_mode=False)
    for mod in (main_module, security, account_auth, api_keys, mcp_server, workflow):
        monkeypatch.setattr(mod, "settings", real_cfg)
    assert mcp_server._find_cached_completed(store, alice_owner, mock_url, require_timestamps=False) is None

    # m3: Search snippet MUST preserve matched keyword even when preceding segment is 500 chars long.
    m3_tid = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV166411c7mF",
        title="搜索锚定",
        transcript="前导" * 250 + "\n核心命中 target_keyword 内容\n后文",
        segments=[
            TranscriptSegment(start=0.0, end=10.0, text="前导" * 250),
            TranscriptSegment(start=10.0, end=15.0, text="核心命中 target_keyword 内容"),
            TranscriptSegment(start=15.0, end=20.0, text="后文补充"),
        ],
        has_timestamps=True,
    )
    m3_res = _mcp_call(
        client, alice_token, "tools/call",
        {"name": "videoinsight_search_transcript", "arguments": {"task_id": m3_tid, "query": "target_keyword", "context_chars": 80}},
    ).json()["result"]["structuredContent"]
    assert len(m3_res["matches"]) == 1
    assert "target_keyword" in m3_res["matches"][0]["text"]

    # M8: CLI multi-page VTT & SRT stitching emits single WEBVTT header and sequential 1..N cue numbering.
    import importlib.util
    cli_path = Path(__file__).resolve().parent.parent / "tools" / "videoinsight_cli.py"
    spec = importlib.util.spec_from_file_location("videoinsight_cli_mod", cli_path)
    assert spec and spec.loader
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    vtt_pages = [
        "WEBVTT\n\n1\n00:00:00.000 --> 00:00:05.000\n第一句\n\n2\n00:00:05.000 --> 00:00:10.000\n第二句\n",
        "WEBVTT\n\n1\n00:00:10.000 --> 00:00:15.000\n第三句\n",
        "WEBVTT\n\n1\n00:00:15.000 --> 00:00:20.000\n第四句\n",
    ]
    stitched_vtt = cli_mod._stitch_subtitles(vtt_pages, "vtt")
    assert stitched_vtt.count("WEBVTT") == 1
    assert "\n3\n00:00:10.000 --> 00:00:15.000\n第三句" in stitched_vtt
    assert "\n4\n00:00:15.000 --> 00:00:20.000\n第四句" in stitched_vtt

    srt_pages = [
        "1\n00:00:00,000 --> 00:00:05,000\n第一句\n",
        "1\n00:00:05,000 --> 00:00:10,000\n第二句\n",
        "1\n00:00:10,000 --> 00:00:15,000\n第三句\n",
    ]
    stitched_srt = cli_mod._stitch_subtitles(srt_pages, "srt")
    assert stitched_srt.startswith("1\n")
    assert "\n2\n00:00:05,000 --> 00:00:10,000\n第二句" in stitched_srt
    assert "\n3\n00:00:10,000 --> 00:00:15,000\n第三句" in stitched_srt


def test_codex_round2_regressions(mcp_env):
    """Covers B2-R2 (interactive routes forbidden for API keys), M6-R2 (per-segment timestamps), m2-R2 (full version hash)."""
    client: TestClient = mcp_env["client"]
    store: SQLiteTaskStore = mcp_env["store"]
    alice_token = mcp_env["alice"]["token"]
    admin_token = mcp_env["admin"]["token"]
    alice_owner = mcp_env["alice"]["owner_id"]

    # B2-R2: Even with an admin browser session cookie present, ANY API key is blocked (403) from
    # interactive cookie, auth, QR-login, and key-management routes before any handler reads session_account().
    client.cookies.set(account_auth.SESSION_COOKIE_NAME, account_auth.create_session())
    for method, path in [
        ("GET", "/auth/me"),
        ("DELETE", "/cookies"),
        ("GET", "/cookies/browser/status"),
        ("GET", "/api-keys"),
        ("POST", "/api-keys"),
        ("GET", "/platform-cookies"),
        ("POST", "/comment-api/login/start"),
    ]:
        for tok in (alice_token, admin_token):
            r = client.request(method, path, headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 403, (method, path, r.status_code, r.text)
    client.cookies.clear()

    # M6-R2: Mixed valid & invalid segments in search -> valid segment gets start/end, zero-length/negative does NOT.
    mixed_tid = _seed_completed_task(
        store,
        owner_id=alice_owner,
        url="https://www.bilibili.com/video/BV188411c7mZ",
        title="混合时间戳测试",
        transcript="零长度 alpha\n负时间 alpha\n正常时间 alpha",
        segments=[
            TranscriptSegment(start=0.0, end=0.0, text="零长度 alpha"),
            TranscriptSegment(start=-2.0, end=5.0, text="负时间 alpha"),
            TranscriptSegment(start=10.0, end=15.0, text="正常时间 alpha"),
        ],
        has_timestamps=True,
    )
    sr = _mcp_call(
        client, alice_token, "tools/call",
        {"name": "videoinsight_search_transcript", "arguments": {"task_id": mixed_tid, "query": "alpha", "limit": 5, "context_chars": 0}},
    ).json()["result"]["structuredContent"]
    by_id = {m["segment_id"]: m for m in sr["matches"]}
    assert "start" not in by_id[1] and "end" not in by_id[1]
    assert "start" not in by_id[2] and "end" not in by_id[2]
    assert by_id[3]["start"] == 10.0 and by_id[3]["end"] == 15.0

    # m2-R2: Equal-length modification beyond char 512 or segment end time MUST change _result_version().
    prefix = "甲" * 600
    t_a = store.get(mixed_tid)
    assert t_a is not None and t_a.result is not None
    r1 = t_a.result.model_copy(update={
        "transcript": prefix + "AAAA",
        "segments": [TranscriptSegment(start=0.0, end=10.0, text=prefix + "AAAA")],
    })
    r2 = t_a.result.model_copy(update={
        "transcript": prefix + "BBBB",
        "segments": [TranscriptSegment(start=0.0, end=10.0, text=prefix + "BBBB")],
    })
    r3 = t_a.result.model_copy(update={
        "transcript": prefix + "AAAA",
        "segments": [TranscriptSegment(start=0.0, end=12.0, text=prefix + "AAAA")],
    })
    v1 = mcp_server._result_version(t_a.model_copy(update={"result": r1}))
    v2 = mcp_server._result_version(t_a.model_copy(update={"result": r2}))
    v3 = mcp_server._result_version(t_a.model_copy(update={"result": r3}))
    assert v1 != v2 and v1 != v3 and v2 != v3


