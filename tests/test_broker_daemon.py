"""Tests for mcp-servers/broker/daemon.py."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
from pathlib import Path

import httpx
import pytest

DAEMON_PATH = Path(__file__).resolve().parent.parent / "mcp-servers" / "broker" / "daemon.py"


def _load_daemon_module():
    spec = importlib.util.spec_from_file_location("broker_daemon", DAEMON_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_temp_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_auth_send_broadcast_threads_and_wait(tmp_path: Path) -> None:
    mod = _load_daemon_module()
    daemon = mod.BrokerDaemon(
        repo_root=tmp_path,
        state_root=tmp_path / "orchestrator-state",
        runtime_dir=tmp_path / "runtime",
        port=0,
        export_debounce_s=60.0,
        enable_toast=False,
        enable_git_commit=False,
    )
    port = await daemon.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            # Health is public
            h = await client.get("/health")
            assert h.status_code == 200

            # Missing/invalid token -> 401
            unauth = await client.get("/presence")
            assert unauth.status_code == 401

            def hdr(acc: str) -> dict[str, str]:
                return {"Authorization": f"Bearer {daemon.token}", "X-Broker-Account": acc}

            # Direct message user1 -> code
            r1 = await client.post(
                "/send",
                headers=hdr("user1"),
                json={"to": "code", "type": "request", "thread_id": "t1", "body": "ping"},
            )
            assert r1.status_code == 200
            m1 = r1.json()

            # Reply code -> user1 with reply_to
            r2 = await client.post(
                "/send",
                headers=hdr("code"),
                json={"to": "user1", "type": "reply", "thread_id": "t1", "reply_to": m1["id"], "body": "pong"},
            )
            assert r2.status_code == 200

            # Broadcast from user2 -> user1 and code (not user2)
            rb = await client.post(
                "/send",
                headers=hdr("user2"),
                json={"to": "*", "type": "fyi", "body": "heads up"},
            )
            assert rb.status_code == 200

            u2_inbox = (await client.get("/inbox", headers=hdr("user2"))).json()["messages"]
            assert u2_inbox == []

            u1_inbox = (await client.get("/inbox", headers=hdr("user1"))).json()["messages"]
            assert len(u1_inbox) == 2
            assert [m["body"] for m in u1_inbox] == ["pong", "heads up"]

            # Already acked on read
            u1_again = (await client.get("/inbox", headers=hdr("user1"))).json()["messages"]
            assert u1_again == []

            # Thread ordering
            t1_msgs = (await client.get("/threads/t1", headers=hdr("user1"))).json()["messages"]
            assert [m["body"] for m in t1_msgs] == ["ping", "pong"]
            assert t1_msgs[1]["reply_to"] == m1["id"]

            # Wait timeout when empty
            w_empty = (await client.get("/wait?timeout=0.2", headers=hdr("user1"))).json()
            assert w_empty["timed_out"] is True
            assert w_empty["messages"] == []

            # Wait wakes immediately when message arrives
            async def delayed_send():
                await asyncio.sleep(0.1)
                await client.post(
                    "/send",
                    headers=hdr("code"),
                    json={"to": "user1", "type": "handoff", "body": "wake up"},
                )

            sender_task = asyncio.create_task(delayed_send())
            w_hit = (await client.get("/wait?timeout=3.0", headers=hdr("user1"))).json()
            await sender_task
            assert w_hit["timed_out"] is False
            assert len(w_hit["messages"]) == 1
            assert w_hit["messages"][0]["body"] == "wake up"
    finally:
        await daemon.stop()


@pytest.mark.asyncio
async def test_head_safe_account_branch_commit(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    (tmp_path / "dirty.txt").write_text("untracked user work\n", encoding="utf-8")
    head_before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    branch_before = subprocess.run(
        ["git", "branch", "--show-current"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    mod = _load_daemon_module()
    daemon = mod.BrokerDaemon(
        repo_root=tmp_path,
        state_root=tmp_path / "orchestrator-state",
        runtime_dir=tmp_path / "runtime",
        port=0,
        export_debounce_s=60.0,
        enable_toast=False,
        enable_git_commit=True,
    )
    await daemon.start()
    try:
        m = daemon.send_message(sender="user1", to="code", body="persist me", msg_type="fyi", thread_id="general")
        res = await daemon.export_and_commit()
        assert res["exported"] == 1
        assert "user1" in res["commits"]

        # Verify acc/user1 exists and contains the exported message JSON
        ls = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "refs/heads/acc/user1"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert f"orchestrator-state/messages/general/{m['id']}.json" in ls

        # Verify main HEAD, current branch, and working tree status are untouched
        head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()
        branch_after = subprocess.run(
            ["git", "branch", "--show-current"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()
        status_after = subprocess.run(
            ["git", "status", "--porcelain"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout
        assert head_after == head_before
        assert branch_after == branch_before
        assert "?? dirty.txt" in status_after
        assert "M " not in status_after
    finally:
        await daemon.stop()
