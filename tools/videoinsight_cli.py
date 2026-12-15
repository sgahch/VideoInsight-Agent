#!/usr/bin/env python3
"""Zero-dependency CLI client for VideoInsight MCP (ideal for long videos & Agent Skills).

Calls the remote VideoInsight Streamable HTTP `/mcp` endpoint, automatically polls
long-running tasks without hitting MCP tool timeouts, stitches paginated transcripts,
and writes complete Markdown / SRT / VTT / JSON outputs directly to local files.

Examples:
  python videoinsight_cli.py check
  python videoinsight_cli.py transcribe "https://www.bilibili.com/video/BV1xx411c7mD" --out transcript.md
  python videoinsight_cli.py transcribe "https://v.douyin.com/..." --format srt --out sub.srt
  python videoinsight_cli.py search <task_id> "向量数据库"
  python videoinsight_cli.py list --limit 10
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class McpClient:
    def __init__(self, endpoint: str, api_key: str, *, insecure_tls: bool = False, ca_bundle: str = "", timeout: float = 45.0) -> None:
        self.endpoint = endpoint
        self.api_key = api_key
        self.timeout = timeout
        self.session_id: str | None = None
        self._initialized = False
        self._rpc_id = 0
        self.ssl_ctx: ssl.SSLContext | None = None
        if ca_bundle:
            self.ssl_ctx = ssl.create_default_context(cafile=ca_bundle)
        elif insecure_tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.ssl_ctx = ctx

    def _post(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_ctx) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                raw = resp.read().decode("utf-8").strip()
                if resp.status == 202 or not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"HTTP {exc.code}: {detail[:400] or exc.reason}") from exc

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._rpc_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method}
        if params is not None:
            payload["params"] = params
        data = self._post(payload) or {}
        if "error" in data:
            raise RuntimeError(f"JSON-RPC error {data['error'].get('code')}: {data['error'].get('message')}")
        return data.get("result") or {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._post(payload)

    def ensure_initialized(self) -> dict[str, Any]:
        if self._initialized:
            return {}
        init = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "videoinsight-cli", "version": "1.0.0"},
            },
        )
        self.notify("notifications/initialized")
        self._initialized = True
        return init

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        self.ensure_initialized()
        res = self.rpc("tools/call", {"name": name, "arguments": arguments})
        is_error = bool(res.get("isError"))
        structured = res.get("structuredContent")
        if isinstance(structured, dict):
            return structured, is_error
        content = res.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("type") == "text":
            return json.loads(content[0]["text"]), is_error
        return res, is_error


def _resolve_endpoint(cli_url: str | None) -> str:
    if cli_url:
        return cli_url if cli_url.endswith("/mcp") else cli_url.rstrip("/") + "/mcp"
    env_mcp = (os.environ.get("VIDEOINSIGHT_MCP_URL") or "").strip()
    if env_mcp:
        return env_mcp
    base = (os.environ.get("VIDEOINSIGHT_BASE_URL") or "http://127.0.0.1:8000").strip().rstrip("/")
    return f"{base}/mcp"


def _cmd_check(client: McpClient) -> int:
    init = client.ensure_initialized()
    tools = client.rpc("tools/list")
    print(json.dumps({"server": init.get("serverInfo"), "protocolVersion": init.get("protocolVersion"), "tools": [t["name"] for t in tools.get("tools", [])]}, ensure_ascii=False, indent=2))
    return 0


def _stitch_subtitles(pages: list[str], fmt: str) -> str:
    """Merge multi-page SRT or VTT outputs with a single WEBVTT header and continuous cue numbering."""
    cues: list[list[str]] = []
    for raw_page in pages:
        text = raw_page.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            continue
        blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
        for block in blocks:
            lines = [ln for ln in block.split("\n") if ln.strip() != ""]
            if not lines:
                continue
            if fmt == "vtt" and lines[0].upper().startswith("WEBVTT"):
                continue
            # Strip per-page numeric cue index so we can re-number globally from 1.
            if len(lines) >= 2 and lines[0].strip().isdigit() and "-->" in lines[1]:
                lines = lines[1:]
            if any("-->" in ln for ln in lines):
                cues.append(lines)
    out_blocks: list[str] = []
    for idx, cue_lines in enumerate(cues, start=1):
        out_blocks.append("\n".join([str(idx), *cue_lines]))
    body = "\n\n".join(out_blocks)
    if fmt == "vtt":
        return f"WEBVTT\n\n{body}\n" if body else "WEBVTT\n"
    return f"{body}\n" if body else ""


def _format_markdown_doc(meta: dict[str, Any], prov: dict[str, Any], task_id: str, body: str) -> str:
    title = meta.get("title") or task_id
    lines = [
        f"# {title}",
        "",
        f"- Task ID: `{task_id}`",
        f"- Platform: `{meta.get('platform') or 'unknown'}`",
        f"- Author: {meta.get('author') or '-'}",
        f"- Source URL: {meta.get('source_url') or '-'}",
        f"- Provenance: `{prov.get('source') or 'unknown'}` (timestamps={prov.get('has_timestamps')}, cache_hit={prov.get('cache_hit')})",
        "",
        "## Transcript",
        "",
        body.strip(),
        "",
    ]
    return "\n".join(lines)


def _cmd_transcribe(client: McpClient, args: argparse.Namespace) -> int:
    payload, is_err = client.call_tool(
        "videoinsight_transcribe_video",
        {
            "url": args.url,
            "format": args.format,
            "wait_seconds": min(25, max(0, args.wait_step)),
            "max_chars": args.max_chars,
        },
    )
    if is_err:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    deadline = time.monotonic() + args.timeout
    task_id = payload.get("task_id")
    while payload.get("status") in {"queued", "running"}:
        if time.monotonic() >= deadline:
            print(f"Timed out waiting for task {task_id}. Resume later with task_id.", file=sys.stderr)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 2
        stage = payload.get("stage") or payload.get("status")
        pct = payload.get("progress")
        pct_text = f" ({pct}%)" if pct is not None else ""
        print(f"[videoinsight] task={task_id} stage={stage}{pct_text}...", file=sys.stderr)
        poll_wait = min(25, max(1, args.wait_step))
        payload, is_err = client.call_tool(
            "videoinsight_get_task",
            {
                "task_id": task_id,
                "format": args.format,
                "wait_seconds": poll_wait,
                "max_chars": args.max_chars,
            },
        )
        if is_err:
            print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1

    if payload.get("status") != "succeeded":
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    # Stitch all remaining pages automatically when cursor is present.
    res = payload.get("result") or {}
    meta = payload.get("metadata") or {}
    prov = payload.get("provenance") or {}
    all_text_parts: list[str] = []
    all_segments: list[dict[str, Any]] = []
    if args.format == "segments":
        all_segments.extend(res.get("segments") or [])
    else:
        all_text_parts.append(res.get("text") or "")

    cursor = res.get("next_cursor")
    page = 1
    while cursor:
        page += 1
        print(f"[videoinsight] fetching page {page}...", file=sys.stderr)
        next_payload, is_err = client.call_tool(
            "videoinsight_get_task",
            {
                "task_id": task_id,
                "format": args.format,
                "cursor": cursor,
                "max_chars": args.max_chars,
                "wait_seconds": 0,
            },
        )
        if is_err:
            print(json.dumps(next_payload, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        next_res = next_payload.get("result") or {}
        if args.format == "segments":
            all_segments.extend(next_res.get("segments") or [])
        else:
            all_text_parts.append(next_res.get("text") or "")
        cursor = next_res.get("next_cursor")

    if args.format == "segments":
        output_text = json.dumps(
            {"task_id": task_id, "metadata": meta, "provenance": prov, "segments": all_segments},
            ensure_ascii=False,
            indent=2,
        )
    elif args.format in {"srt", "vtt"}:
        output_text = _stitch_subtitles(all_text_parts, args.format)
    else:
        joined = "".join(all_text_parts)
        if args.out and Path(args.out).suffix.lower() == ".md":
            output_text = _format_markdown_doc(meta, prov, str(task_id), joined)
        else:
            output_text = joined

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
        print(f"[videoinsight] saved {len(output_text)} chars to {out_path}", file=sys.stderr)
    else:
        print(output_text)
    return 0


def _cmd_search(client: McpClient, args: argparse.Namespace) -> int:
    payload, is_err = client.call_tool(
        "videoinsight_search_transcript",
        {
            "task_id": args.task_id,
            "query": args.query,
            "limit": args.limit,
            "context_chars": args.context,
        },
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if is_err else 0


def _cmd_list(client: McpClient, args: argparse.Namespace) -> int:
    tool_args: dict[str, Any] = {"limit": args.limit}
    if args.status:
        tool_args["status"] = args.status
    payload, is_err = client.call_tool("videoinsight_list_tasks", tool_args)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if is_err else 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="VideoInsight MCP CLI")
    parser.add_argument("--url", dest="mcp_url", default=None, help="VideoInsight base or /mcp URL")
    parser.add_argument("--api-key", dest="api_key", default=None, help="Personal API Key (vi_live_...)")
    parser.add_argument("--insecure", action="store_true", help="Disable TLS verification (self-signed HTTPS only)")
    parser.add_argument("--ca-bundle", default=os.environ.get("VIDEOINSIGHT_CA_BUNDLE", ""), help="Custom CA PEM file")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Test connectivity and list available MCP tools")

    p_tr = sub.add_parser("transcribe", help="Transcribe a video URL and fetch full output")
    p_tr.add_argument("url", help="Video URL or platform share text")
    p_tr.add_argument("--format", choices=["text", "segments", "srt", "vtt"], default="text")
    p_tr.add_argument("--out", default=None, help="Write complete output to a local file (.md / .txt / .srt / .json)")
    p_tr.add_argument("--timeout", type=int, default=600, help="Total wait timeout in seconds (default: 600)")
    p_tr.add_argument("--wait-step", type=int, default=15, help="Per-poll wait seconds (0-25, default: 15)")
    p_tr.add_argument("--max-chars", type=int, default=10000, help="Page size (500-12000, default: 10000)")

    p_se = sub.add_parser("search", help="Search keywords in a completed task transcript")
    p_se.add_argument("task_id", help="Completed task ID")
    p_se.add_argument("query", help="Search keywords")
    p_se.add_argument("--limit", type=int, default=6)
    p_se.add_argument("--context", type=int, default=240)

    p_ls = sub.add_parser("list", help="List recent tasks for your account")
    p_ls.add_argument("--limit", type=int, default=10)
    p_ls.add_argument("--status", choices=["queued", "running", "paused", "succeeded", "failed"], default=None)

    args = parser.parse_args()
    endpoint = _resolve_endpoint(args.mcp_url)
    api_key = (args.api_key or os.environ.get("VIDEOINSIGHT_API_KEY") or "").strip()
    insecure = args.insecure or (os.environ.get("VIDEOINSIGHT_INSECURE_TLS") or "").strip().lower() in {"1", "true", "yes"}
    client = McpClient(endpoint, api_key, insecure_tls=insecure, ca_bundle=args.ca_bundle)

    if args.command == "check":
        return _cmd_check(client)
    if args.command == "transcribe":
        return _cmd_transcribe(client, args)
    if args.command == "search":
        return _cmd_search(client, args)
    if args.command == "list":
        return _cmd_list(client, args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
