#!/usr/bin/env python3
"""Per-instance stdio MCP shim that relays to the localhost broker daemon.

Reads identity from ``ORCH_ACCOUNT`` (set by launch_user_n.ps1 or Claude Code
MCP env), auto-starts ``daemon.py`` if needed, exposes multiway messaging tools
with progress-heartbeated ``wait_for_message``, and preserves all legacy
``orchestrator-mcp`` tools.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import Context

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ORCH_SERVER_PATH = REPO_ROOT / "mcp-servers" / "orchestrator-mcp" / "run_server.py"
DAEMON_PATH = Path(__file__).resolve().parent / "daemon.py"
DEFAULT_RUNTIME_DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "claude-broker"

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_WAIT_SLICE_S = 15
_MAX_WAIT_S = 600


def get_account() -> str:
    """Return validated ORCH_ACCOUNT from environment."""
    acc = os.environ.get("ORCH_ACCOUNT", "").strip()
    if not acc or not _ACCOUNT_RE.match(acc):
        raise RuntimeError(
            "ORCH_ACCOUNT environment variable is missing or invalid "
            f"(got {acc!r}; must match {_ACCOUNT_RE.pattern})."
        )
    return acc


def _load_legacy_orchestrator():
    spec = importlib.util.spec_from_file_location("orchestrator_mcp_legacy", ORCH_SERVER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {ORCH_SERVER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BrokerClient:
    """Async HTTP client to the localhost broker daemon with auto-start."""

    def __init__(self, runtime_dir: Path | None = None, daemon_path: Path = DAEMON_PATH) -> None:
        self.runtime_dir = Path(runtime_dir) if runtime_dir else DEFAULT_RUNTIME_DIR
        self.info_path = self.runtime_dir / "broker.json"
        self.daemon_path = daemon_path

    def _read_info(self) -> dict[str, Any] | None:
        if not self.info_path.exists():
            return None
        try:
            return json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    async def _is_healthy(self, info: dict[str, Any]) -> bool:
        url = f"http://{info.get('host', '127.0.0.1')}:{info['port']}/health"
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(url)
                return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def _spawn_daemon(self) -> None:
        exe = sys.executable
        if sys.platform == "win32":
            pythonw = Path(exe).with_name("pythonw.exe")
            if pythonw.exists():
                exe = str(pythonw)
        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            )
        subprocess.Popen(
            [exe, str(self.daemon_path)],
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

    async def ensure_daemon(self, startup_timeout_s: float = 5.0) -> dict[str, Any]:
        info = self._read_info()
        if info and await self._is_healthy(info):
            return info

        self._spawn_daemon()
        deadline = time.monotonic() + startup_timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            info = self._read_info()
            if info and await self._is_healthy(info):
                return info
        raise RuntimeError("Broker daemon failed to start within timeout")

    async def request(
        self,
        method: str,
        path: str,
        account: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        info = await self.ensure_daemon()
        base_url = f"http://{info.get('host', '127.0.0.1')}:{info['port']}"
        headers = {
            "Authorization": f"Bearer {info['token']}",
            "X-Broker-Account": account,
        }
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_s) as client:
            resp = await client.request(method, path, json=json_body, params=params, headers=headers)
            data = resp.json()
            if resp.status_code >= 400:
                raise RuntimeError(data.get("error", f"Broker HTTP {resp.status_code}"))
            return data


_legacy = _load_legacy_orchestrator()
srv = _legacy.srv
_client = BrokerClient()


def _enforce_identity(account: str) -> str:
    expected = get_account()
    if account != expected:
        raise ValueError(f"Account mismatch: instance identity is {expected!r}, got {account!r}")
    return expected


@srv.tool(
    name="send_message",
    description=(
        "Send a direct message, broadcast ('*'), or threaded message to another "
        "Claude instance via the localhost broker. Identity is bound to ORCH_ACCOUNT."
    ),
)
async def send_message(
    to: str,
    body: str,
    type: Literal["request", "reply", "handoff", "verdict", "fyi"] = "fyi",
    thread_id: str | None = None,
    reply_to: str | None = None,
) -> dict[str, Any]:
    acc = get_account()
    return await _client.request(
        "POST",
        "/send",
        account=acc,
        json_body={
            "to": to,
            "body": body,
            "type": type,
            "thread_id": thread_id,
            "reply_to": reply_to,
        },
    )


@srv.tool(
    name="read_inbox",
    description=(
        "Read direct and broadcast messages addressed to this instance. "
        "Marks returned messages as read."
    ),
)
async def read_inbox(
    unread_only: bool = True,
    limit: int = 20,
    thread_id: str | None = None,
) -> dict[str, Any]:
    acc = get_account()
    params: dict[str, Any] = {"unread_only": str(unread_only).lower(), "limit": limit, "ack": "true"}
    if thread_id:
        params["thread_id"] = thread_id
    return await _client.request("GET", "/inbox", account=acc, params=params)


@srv.tool(
    name="wait_for_message",
    description=(
        "Wait for an incoming message to this instance. Sends MCP progress "
        "heartbeats every 15s to prevent 60s client timeouts; capped at 600s."
    ),
)
async def wait_for_message(
    ctx: Context | None = None,
    timeout_s: int = 60,
    thread_id: str | None = None,
) -> dict[str, Any]:
    acc = get_account()
    total = max(1, min(int(timeout_s), _MAX_WAIT_S))
    elapsed = 0
    while elapsed < total:
        slice_s = min(_WAIT_SLICE_S, total - elapsed)
        params: dict[str, Any] = {"timeout": slice_s}
        if thread_id:
            params["thread_id"] = thread_id
        res = await _client.request(
            "GET",
            "/wait",
            account=acc,
            params=params,
            timeout_s=slice_s + 10.0,
        )
        if res.get("messages"):
            return res
        elapsed += slice_s
        if ctx is not None:
            await ctx.report_progress(elapsed, total, message=f"Waiting for messages ({elapsed}/{total}s)")
    return {"messages": [], "timed_out": True}


@srv.tool(
    name="list_threads",
    description="List active message threads with total and unread counts for this instance.",
)
async def list_threads() -> dict[str, Any]:
    acc = get_account()
    return await _client.request("GET", "/threads", account=acc)


@srv.tool(
    name="read_thread",
    description="Read ordered messages in a named thread (defaults to 'general').",
)
async def read_thread(thread_id: str = "general", limit: int = 50) -> dict[str, Any]:
    acc = get_account()
    return await _client.request("GET", f"/threads/{thread_id}", account=acc, params={"limit": limit})


@srv.tool(
    name="who_is_online",
    description="List connected instances, their last_seen timestamp, and whether they are waiting.",
)
async def who_is_online() -> dict[str, Any]:
    acc = get_account()
    return await _client.request("GET", "/presence", account=acc)


_orig_get_context_bundle = _legacy.get_context_bundle


async def _broker_get_context_bundle(
    account: str,
    memory_limit: int = 5,
    memory_hours: int = 24,
    scratchpad_id: str = "shared",
) -> dict[str, Any]:
    _enforce_identity(account)
    bundle = _orig_get_context_bundle(
        account=account,
        memory_limit=memory_limit,
        memory_hours=memory_hours,
        scratchpad_id=scratchpad_id,
    )
    try:
        inbox = await _client.request(
            "GET", "/inbox", account=account, params={"unread_only": "true", "limit": 20, "ack": "false"}
        )
        general = await _client.request("GET", "/threads/general", account=account, params={"limit": 10})
        bundle["inbox"] = inbox.get("messages", [])
        bundle["general_thread"] = general.get("messages", [])
    except Exception as exc:
        bundle["broker_warning"] = str(exc)
    return bundle


# Replace legacy get_context_bundle tool handler so bootstrap includes inbox + general thread.
if hasattr(srv, "_tool_manager") and hasattr(srv._tool_manager, "_tools"):
    tool_obj = srv._tool_manager._tools.get("get_context_bundle")
    if tool_obj is not None:
        tool_obj.fn = _broker_get_context_bundle


def main() -> None:
    get_account()
    _legacy._ensure_dirs()
    try:
        srv.run(transport="stdio")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
