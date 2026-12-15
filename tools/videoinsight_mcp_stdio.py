#!/usr/bin/env python3
"""Zero-dependency local stdio <-> Streamable HTTP MCP bridge for VideoInsight Agent.

Use this bridge for MCP hosts that only support local stdio servers (e.g. Claude Desktop
or older MCP clients), or when you want explicit TLS control against a self-signed server.

Environment variables:
  VIDEOINSIGHT_MCP_URL       Full MCP endpoint (e.g. https://38.76.203.181:8443/mcp)
  VIDEOINSIGHT_BASE_URL      Alternative base URL (automatically appends /mcp)
  VIDEOINSIGHT_API_KEY       Personal API Key (vi_live_...) generated in VideoInsight
  VIDEOINSIGHT_INSECURE_TLS  Set to "1" only when connecting to a trusted self-signed HTTPS host
  VIDEOINSIGHT_CA_BUNDLE     Optional path to a custom CA certificate PEM file
  VIDEOINSIGHT_TIMEOUT       HTTP request timeout in seconds (default: 45)
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from typing import Any


def _resolve_endpoint() -> str:
    url = (os.environ.get("VIDEOINSIGHT_MCP_URL") or "").strip()
    if url:
        return url
    base = (os.environ.get("VIDEOINSIGHT_BASE_URL") or "http://127.0.0.1:8000").strip().rstrip("/")
    return f"{base}/mcp"


def _build_ssl_context() -> ssl.SSLContext | None:
    ca_bundle = (os.environ.get("VIDEOINSIGHT_CA_BUNDLE") or "").strip()
    if ca_bundle:
        return ssl.create_default_context(cafile=ca_bundle)
    if (os.environ.get("VIDEOINSIGHT_INSECURE_TLS") or "").strip().lower() in {"1", "true", "yes"}:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def _write_message(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_reply(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    endpoint = _resolve_endpoint()
    api_key = (os.environ.get("VIDEOINSIGHT_API_KEY") or "").strip()
    timeout = float(os.environ.get("VIDEOINSIGHT_TIMEOUT") or "45")
    ssl_ctx = _build_ssl_context()
    session_id: str | None = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_message(_error_reply(None, -32700, f"Invalid JSON on stdin: {exc}"))
            continue

        is_notification = isinstance(message, dict) and "id" not in message
        rpc_id = message.get("id") if isinstance(message, dict) else None
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    session_id = sid
                raw_resp = resp.read().decode("utf-8").strip()
                if resp.status == 202 or not raw_resp:
                    continue
                parsed = json.loads(raw_resp)
                _write_message(parsed)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            if not is_notification:
                _write_message(
                    _error_reply(
                        rpc_id,
                        -32000,
                        f"VideoInsight MCP HTTP {exc.code}: {detail[:400] or exc.reason}",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            if not is_notification:
                _write_message(_error_reply(rpc_id, -32000, f"VideoInsight MCP connection failed: {exc}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
