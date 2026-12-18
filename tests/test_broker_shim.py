"""Tests for mcp-servers/broker/shim.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SHIM_PATH = Path(__file__).resolve().parent.parent / "mcp-servers" / "broker" / "shim.py"


def _load_shim_module():
    spec = importlib.util.spec_from_file_location("broker_shim", SHIM_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_orch_account_required_and_legacy_tools_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_shim_module()
    monkeypatch.delenv("ORCH_ACCOUNT", raising=False)
    with pytest.raises(RuntimeError, match="ORCH_ACCOUNT"):
        mod.get_account()

    monkeypatch.setenv("ORCH_ACCOUNT", "user1")
    assert mod.get_account() == "user1"

    with pytest.raises(ValueError, match="Account mismatch"):
        mod._enforce_identity("user2")

    tools = mod.srv._tool_manager._tools
    for expected in (
        "create_task",
        "claim_task",
        "get_context_bundle",
        "send_message",
        "read_inbox",
        "wait_for_message",
        "list_threads",
        "read_thread",
        "who_is_online",
    ):
        assert expected in tools, f"missing tool {expected}"


@pytest.mark.asyncio
async def test_wait_for_message_sends_progress_heartbeats(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_shim_module()
    monkeypatch.setenv("ORCH_ACCOUNT", "code")
    monkeypatch.setattr(mod, "_WAIT_SLICE_S", 1)

    calls: list[dict] = []

    async def fake_request(method, path, account, json_body=None, params=None, timeout_s=10.0):
        calls.append({"method": method, "path": path, "account": account, "params": params})
        return {"messages": [], "timed_out": True}

    monkeypatch.setattr(mod._client, "request", fake_request)

    progress_events: list[tuple[float, float, str | None]] = []

    class FakeCtx:
        async def report_progress(self, progress: float, total: float, message: str | None = None) -> None:
            progress_events.append((progress, total, message))

    res = await mod.wait_for_message(ctx=FakeCtx(), timeout_s=3)
    assert res["timed_out"] is True
    assert len(calls) == 3
    assert len(progress_events) == 3
    assert progress_events[-1][0] == 3
    assert progress_events[-1][1] == 3
