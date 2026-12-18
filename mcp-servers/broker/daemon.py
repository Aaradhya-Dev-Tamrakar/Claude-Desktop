#!/usr/bin/env python3
"""Persistent localhost HTTP broker for multi-account Claude coordination.

Runs on 127.0.0.1 with a random bearer token, SQLite (WAL) message store,
per-account asyncio.Condition wakeups, rate-limited Windows toast alerts for
idle chat accounts, and HEAD-safe git commits to ``refs/heads/acc/<account>``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATE_ROOT = REPO_ROOT / "orchestrator-state"
DEFAULT_RUNTIME_DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "claude-broker"

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_THREAD_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_VALID_TYPES = frozenset({"request", "reply", "handoff", "verdict", "fyi"})
_TOAST_COOLDOWN_S = 120.0
_MAX_WAIT_SLICE_S = 60.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_ident(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not value or not pattern.match(value):
        raise ValueError(f"invalid {label} {value!r}: must match {pattern.pattern}")
    return value


class SingleInstanceLock:
    """Exclusive OS file lock preventing duplicate broker daemons."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp: Any = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fp.seek(0)
            self._fp.truncate()
            self._fp.write(str(os.getpid()))
            self._fp.flush()
            return True
        except OSError:
            self._fp.close()
            self._fp = None
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None


class BrokerDaemon:
    """Asyncio HTTP broker with SQLite WAL store and HEAD-safe git commits."""

    def __init__(
        self,
        repo_root: Path = REPO_ROOT,
        state_root: Path | None = None,
        runtime_dir: Path | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        export_debounce_s: float = 60.0,
        enable_toast: bool = True,
        enable_git_commit: bool = True,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.state_root = Path(state_root) if state_root else self.repo_root / "orchestrator-state"
        self.runtime_dir = Path(runtime_dir) if runtime_dir else DEFAULT_RUNTIME_DIR
        self.host = host
        self.port = port
        self.token = token or secrets.token_urlsafe(24)
        self.export_debounce_s = export_debounce_s
        self.enable_toast = enable_toast
        self.enable_git_commit = enable_git_commit

        self.db_path = self.runtime_dir / "broker.sqlite"
        self.info_path = self.runtime_dir / "broker.json"
        self.messages_dir = self.state_root / "messages"

        self._conn: sqlite3.Connection | None = None
        self._server: asyncio.Server | None = None
        self._conditions: dict[str, asyncio.Condition] = {}
        self._git_lock = asyncio.Lock()
        self._export_task: asyncio.Task[None] | None = None
        self._last_toast: dict[str, float] = {}
        self._shutting_down = False

    def _init_db(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                recipient TEXT NOT NULL,
                type TEXT NOT NULL,
                reply_to TEXT,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                exported INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_messages_thread_created
                ON messages(thread_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_messages_recipient_created
                ON messages(recipient, created_at);

            CREATE TABLE IF NOT EXISTS reads (
                account TEXT NOT NULL,
                message_id TEXT NOT NULL,
                read_at TEXT NOT NULL,
                PRIMARY KEY (account, message_id)
            );

            CREATE TABLE IF NOT EXISTS presence (
                account TEXT PRIMARY KEY,
                last_seen TEXT NOT NULL,
                waiting INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.commit()
        self._conn = conn

    def _cond(self, account: str) -> asyncio.Condition:
        cond = self._conditions.get(account)
        if cond is None:
            cond = asyncio.Condition()
            self._conditions[account] = cond
        return cond

    async def start(self) -> int:
        """Start the HTTP server and write broker.json; returns bound port."""
        self._init_db()
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        info = {
            "host": self.host,
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "started_at": _now_iso(),
        }
        tmp = self.info_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
        tmp.replace(self.info_path)
        return self.port

    async def stop(self) -> None:
        """Flush pending exports and shut down cleanly."""
        self._shutting_down = True
        if self._export_task and not self._export_task.done():
            self._export_task.cancel()
            try:
                await self._export_task
            except asyncio.CancelledError:
                pass
        await self.export_and_commit()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        try:
            self.info_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _schedule_export(self) -> None:
        if self._shutting_down:
            return
        if self._export_task and not self._export_task.done():
            return
        self._export_task = asyncio.create_task(self._debounced_export())

    async def _debounced_export(self) -> None:
        await asyncio.sleep(self.export_debounce_s)
        await self.export_and_commit()

    def _touch_presence(self, account: str, waiting: int | None = None) -> None:
        assert self._conn is not None
        now = _now_iso()
        if waiting is None:
            self._conn.execute(
                """
                INSERT INTO presence(account, last_seen, waiting)
                VALUES (?, ?, 0)
                ON CONFLICT(account) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (account, now),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO presence(account, last_seen, waiting)
                VALUES (?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    waiting = excluded.waiting
                """,
                (account, now, waiting),
            )
        self._conn.commit()

    async def _notify_recipients(self, sender: str, recipient: str, thread_id: str, msg_type: str) -> None:
        assert self._conn is not None
        if recipient == "*":
            rows = self._conn.execute("SELECT account, waiting FROM presence").fetchall()
            targets = [(r["account"], int(r["waiting"])) for r in rows if r["account"] != sender]
            known = {t[0] for t in targets}
            for acc in self._conditions:
                if acc != sender and acc not in known:
                    targets.append((acc, 0))
        else:
            row = self._conn.execute(
                "SELECT waiting FROM presence WHERE account = ?", (recipient,)
            ).fetchone()
            targets = [(recipient, int(row["waiting"]) if row else 0)]

        for acc, is_waiting in targets:
            cond = self._cond(acc)
            async with cond:
                cond.notify_all()
            if not is_waiting and self.enable_toast:
                self._maybe_toast(acc, sender, thread_id, msg_type)

    def _maybe_toast(self, recipient: str, sender: str, thread_id: str, msg_type: str) -> None:
        if sys.platform != "win32":
            return
        now = time.monotonic()
        last = self._last_toast.get(recipient, 0.0)
        if (now - last) < _TOAST_COOLDOWN_S:
            return
        self._last_toast[recipient] = now
        title = f"Claude Broker [{recipient}]"
        body = f"{sender} sent {msg_type} in #{thread_id}. Open tab and run read_inbox."
        ps_script = (
            "$ErrorActionPreference = 'SilentlyContinue'\n"
            "if (Get-Module -ListAvailable -Name BurntToast) {\n"
            f"  New-BurntToastNotification -Text {json.dumps(title)}, {json.dumps(body)} | Out-Null\n"
            "} else {\n"
            "  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null\n"
            "  $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)\n"
            "  $nodes = $xml.GetElementsByTagName('text')\n"
            f"  $nodes.Item(0).AppendChild($xml.CreateTextNode({json.dumps(title)})) > $null\n"
            f"  $nodes.Item(1).AppendChild($xml.CreateTextNode({json.dumps(body)})) > $null\n"
            "  $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
            "  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Claude.Broker').Show($toast)\n"
            "}\n"
        )
        try:
            script_path = self.runtime_dir / "toast.ps1"
            script_path.write_text(ps_script, encoding="utf-8")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError:
            pass

    def send_message(
        self,
        sender: str,
        to: str,
        body: str,
        msg_type: str = "fyi",
        thread_id: str | None = None,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        assert self._conn is not None
        _validate_ident(sender, _ACCOUNT_RE, "sender")
        if to != "*":
            _validate_ident(to, _ACCOUNT_RE, "recipient")
        if msg_type not in _VALID_TYPES:
            raise ValueError(f"invalid type {msg_type!r}: must be one of {sorted(_VALID_TYPES)}")
        if not body or not body.strip():
            raise ValueError("message body cannot be empty")
        thread = _validate_ident(thread_id or "general", _THREAD_RE, "thread_id")

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        msg_id = f"msg_{stamp}_{secrets.token_hex(4)}"
        created_at = _now_iso()

        self._conn.execute(
            """
            INSERT INTO messages(id, thread_id, sender, recipient, type, reply_to, body, created_at, exported)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (msg_id, thread, sender, to, msg_type, reply_to, body, created_at),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO reads(account, message_id, read_at) VALUES (?, ?, ?)",
            (sender, msg_id, created_at),
        )
        self._conn.commit()
        self._touch_presence(sender)
        self._schedule_export()

        return {
            "id": msg_id,
            "thread_id": thread,
            "sender": sender,
            "recipient": to,
            "type": msg_type,
            "reply_to": reply_to,
            "body": body,
            "created_at": created_at,
        }

    def get_inbox(
        self,
        account: str,
        unread_only: bool = True,
        limit: int = 20,
        thread_id: str | None = None,
        ack: bool = True,
    ) -> list[dict[str, Any]]:
        assert self._conn is not None
        _validate_ident(account, _ACCOUNT_RE, "account")
        self._touch_presence(account)

        clauses = ["(m.recipient = ? OR m.recipient = '*')", "m.sender != ?"]
        params: list[Any] = [account, account]
        if thread_id:
            _validate_ident(thread_id, _THREAD_RE, "thread_id")
            clauses.append("m.thread_id = ?")
            params.append(thread_id)
        if unread_only:
            clauses.append("r.message_id IS NULL")

        sql = f"""
            SELECT m.*, (r.message_id IS NOT NULL) AS is_read
            FROM messages m
            LEFT JOIN reads r ON r.message_id = m.id AND r.account = ?
            WHERE {' AND '.join(clauses)}
            ORDER BY m.created_at ASC, m.rowid ASC
            LIMIT ?
        """
        rows = self._conn.execute(sql, [account, *params, max(1, min(limit, 200))]).fetchall()
        items = [
            {
                "id": row["id"],
                "thread_id": row["thread_id"],
                "sender": row["sender"],
                "recipient": row["recipient"],
                "type": row["type"],
                "reply_to": row["reply_to"],
                "body": row["body"],
                "created_at": row["created_at"],
                "read": bool(row["is_read"]),
            }
            for row in rows
        ]
        if ack and items:
            now = _now_iso()
            self._conn.executemany(
                "INSERT OR IGNORE INTO reads(account, message_id, read_at) VALUES (?, ?, ?)",
                [(account, item["id"], now) for item in items],
            )
            self._conn.commit()
        return items

    def ack_messages(self, account: str, message_ids: list[str]) -> int:
        assert self._conn is not None
        _validate_ident(account, _ACCOUNT_RE, "account")
        now = _now_iso()
        self._conn.executemany(
            "INSERT OR IGNORE INTO reads(account, message_id, read_at) VALUES (?, ?, ?)",
            [(account, mid, now) for mid in message_ids],
        )
        self._conn.commit()
        return len(message_ids)

    def list_threads(self, account: str) -> list[dict[str, Any]]:
        assert self._conn is not None
        _validate_ident(account, _ACCOUNT_RE, "account")
        rows = self._conn.execute(
            """
            SELECT
                m.thread_id,
                COUNT(*) AS message_count,
                MAX(m.created_at) AS last_activity,
                SUM(
                    CASE WHEN (m.recipient = ? OR m.recipient = '*')
                              AND m.sender != ?
                              AND r.message_id IS NULL
                    THEN 1 ELSE 0 END
                ) AS unread_count
            FROM messages m
            LEFT JOIN reads r ON r.message_id = m.id AND r.account = ?
            GROUP BY m.thread_id
            ORDER BY last_activity DESC
            """,
            (account, account, account),
        ).fetchall()
        return [
            {
                "thread_id": row["thread_id"],
                "message_count": int(row["message_count"]),
                "unread_count": int(row["unread_count"] or 0),
                "last_activity": row["last_activity"],
            }
            for row in rows
        ]

    def read_thread(self, thread_id: str = "general", limit: int = 50) -> list[dict[str, Any]]:
        assert self._conn is not None
        _validate_ident(thread_id, _THREAD_RE, "thread_id")
        rows = self._conn.execute(
            """
            SELECT * FROM (
                SELECT rowid AS _rid, * FROM messages
                WHERE thread_id = ?
                ORDER BY created_at DESC, _rid DESC
                LIMIT ?
            ) sub
            ORDER BY created_at ASC, _rid ASC
            """,
            (thread_id, max(1, min(limit, 200))),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "thread_id": row["thread_id"],
                "sender": row["sender"],
                "recipient": row["recipient"],
                "type": row["type"],
                "reply_to": row["reply_to"],
                "body": row["body"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def get_presence(self) -> list[dict[str, Any]]:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT account, last_seen, waiting FROM presence ORDER BY account ASC"
        ).fetchall()
        return [
            {
                "account": row["account"],
                "last_seen": row["last_seen"],
                "waiting": bool(row["waiting"]),
            }
            for row in rows
        ]

    async def export_and_commit(self) -> dict[str, Any]:
        """Export unexported messages to JSON and commit per-sender to acc/<sender>."""
        if self._conn is None:
            return {"exported": 0, "commits": {}}
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE exported = 0 ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        if not rows:
            return {"exported": 0, "commits": {}}

        by_sender: dict[str, list[Path]] = {}
        exported_ids: list[str] = []
        for row in rows:
            thread_dir = self.messages_dir / row["thread_id"]
            thread_dir.mkdir(parents=True, exist_ok=True)
            out_path = thread_dir / f"{row['id']}.json"
            payload = {
                "id": row["id"],
                "thread_id": row["thread_id"],
                "sender": row["sender"],
                "recipient": row["recipient"],
                "type": row["type"],
                "reply_to": row["reply_to"],
                "body": row["body"],
                "created_at": row["created_at"],
            }
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            by_sender.setdefault(row["sender"], []).append(out_path)
            exported_ids.append(row["id"])

        commits: dict[str, str] = {}
        if self.enable_git_commit and (self.repo_root / ".git").exists():
            async with self._git_lock:
                for sender, paths in by_sender.items():
                    live_status = self.state_root / "live-status" / f"{sender}.json"
                    if live_status.exists():
                        paths.append(live_status)
                    sha = await asyncio.to_thread(self._commit_account_ref, sender, paths)
                    if sha:
                        commits[sender] = sha

        self._conn.executemany(
            "UPDATE messages SET exported = 1 WHERE id = ?",
            [(mid,) for mid in exported_ids],
        )
        self._conn.commit()
        return {"exported": len(exported_ids), "commits": commits}

    def _run_git(self, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_root,
            env=merged_env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _commit_account_ref(self, account: str, files: list[Path]) -> str | None:
        """Commit files to refs/heads/acc/<account> without touching HEAD or index."""
        ref = f"refs/heads/acc/{account}"
        for _ in range(2):
            rev = self._run_git(["rev-parse", "--verify", ref])
            old_sha = rev.stdout.strip() if rev.returncode == 0 else ""
            base_sha = old_sha
            if not base_sha:
                main_rev = self._run_git(["rev-parse", "--verify", "main"])
                if main_rev.returncode == 0:
                    base_sha = main_rev.stdout.strip()

            with tempfile.TemporaryDirectory() as tmpdir:
                index_file = str(Path(tmpdir) / "index")
                env = {"GIT_INDEX_FILE": index_file}
                if base_sha:
                    rt = self._run_git(["read-tree", base_sha], env=env)
                    if rt.returncode != 0:
                        return None

                for path in files:
                    try:
                        rel = path.resolve().relative_to(self.repo_root.resolve()).as_posix()
                    except ValueError:
                        continue
                    ho = self._run_git(["hash-object", "-w", str(path)], env=env)
                    if ho.returncode != 0:
                        continue
                    blob_sha = ho.stdout.strip()
                    self._run_git(
                        ["update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{rel}"],
                        env=env,
                    )

                wt = self._run_git(["write-tree"], env=env)
                if wt.returncode != 0:
                    return None
                tree_sha = wt.stdout.strip()

                commit_args = ["commit-tree", tree_sha]
                if base_sha:
                    commit_args.extend(["-p", base_sha])
                commit_args.extend(["-m", f"chore(broker): sync {account} state ({len(files)} file(s))"])
                ct = self._run_git(commit_args, env=env)
                if ct.returncode != 0:
                    return None
                new_sha = ct.stdout.strip()

                ur_args = ["update-ref", ref, new_sha]
                if old_sha:
                    ur_args.append(old_sha)
                else:
                    ur_args.append("0" * 40)
                ur = self._run_git(ur_args)
                if ur.returncode == 0:
                    return new_sha
        return None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw_line:
                return
            parts = raw_line.decode("utf-8", errors="replace").strip().split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, {"error": "malformed request"})
                return
            method, target = parts[0].upper(), parts[1]

            headers: dict[str, str] = {}
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if hline in (b"\r\n", b"\n", b""):
                    break
                if b":" in hline:
                    k, v = hline.decode("utf-8", errors="replace").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            body_bytes = b""
            if "content-length" in headers:
                length = int(headers["content-length"])
                if length > 0:
                    body_bytes = await asyncio.wait_for(reader.readexactly(length), timeout=10.0)

            parsed = urlparse(target)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                await self._send_json(writer, 200, {"status": "ok", "pid": os.getpid()})
                return

            auth = headers.get("authorization", "")
            if auth != f"Bearer {self.token}":
                await self._send_json(writer, 401, {"error": "unauthorized"})
                return

            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            account = headers.get("x-broker-account") or payload.get("account") or qs.get("account", [""])[0]

            if method == "POST" and path == "/send":
                msg = self.send_message(
                    sender=account or payload["sender"],
                    to=payload["to"],
                    body=payload["body"],
                    msg_type=payload.get("type", "fyi"),
                    thread_id=payload.get("thread_id"),
                    reply_to=payload.get("reply_to"),
                )
                await self._notify_recipients(msg["sender"], msg["recipient"], msg["thread_id"], msg["type"])
                await self._send_json(writer, 200, msg)
            elif method == "GET" and path == "/inbox":
                unread_only = qs.get("unread_only", ["true"])[0].lower() != "false"
                ack = qs.get("ack", ["true"])[0].lower() != "false"
                limit = int(qs.get("limit", ["20"])[0])
                thread_id = qs.get("thread_id", [None])[0]
                msgs = self.get_inbox(account, unread_only=unread_only, limit=limit, thread_id=thread_id, ack=ack)
                await self._send_json(writer, 200, {"messages": msgs})
            elif method == "POST" and path == "/ack":
                count = self.ack_messages(account, payload.get("message_ids", []))
                await self._send_json(writer, 200, {"acked": count})
            elif method == "GET" and path == "/wait":
                timeout = min(float(qs.get("timeout", ["15"])[0]), _MAX_WAIT_SLICE_S)
                thread_id = qs.get("thread_id", [None])[0]
                result = await self._wait_for_messages(account, timeout=timeout, thread_id=thread_id)
                await self._send_json(writer, 200, result)
            elif method == "GET" and path == "/threads":
                await self._send_json(writer, 200, {"threads": self.list_threads(account)})
            elif method == "GET" and path.startswith("/threads/"):
                tid = path.split("/threads/", 1)[1]
                limit = int(qs.get("limit", ["50"])[0])
                await self._send_json(writer, 200, {"thread_id": tid, "messages": self.read_thread(tid, limit=limit)})
            elif method == "GET" and path == "/presence":
                await self._send_json(writer, 200, {"accounts": self.get_presence()})
            elif method == "POST" and path == "/heartbeat":
                _validate_ident(account, _ACCOUNT_RE, "account")
                self._touch_presence(account)
                await self._send_json(writer, 200, {"ok": True, "account": account})
            elif method == "POST" and path == "/export":
                res = await self.export_and_commit()
                await self._send_json(writer, 200, res)
            else:
                await self._send_json(writer, 404, {"error": f"not found: {method} {path}"})
        except ValueError as exc:
            await self._send_json(writer, 400, {"error": str(exc)})
        except Exception as exc:
            await self._send_json(writer, 500, {"error": str(exc)})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _wait_for_messages(
        self, account: str, timeout: float = 15.0, thread_id: str | None = None
    ) -> dict[str, Any]:
        _validate_ident(account, _ACCOUNT_RE, "account")
        msgs = self.get_inbox(account, unread_only=True, thread_id=thread_id, ack=True)
        if msgs:
            return {"messages": msgs, "timed_out": False}

        self._touch_presence(account, waiting=1)
        cond = self._cond(account)
        try:
            async with cond:
                try:
                    await asyncio.wait_for(cond.wait(), timeout=max(0.1, timeout))
                except asyncio.TimeoutError:
                    return {"messages": [], "timed_out": True}
            msgs = self.get_inbox(account, unread_only=True, thread_id=thread_id, ack=True)
            return {"messages": msgs, "timed_out": len(msgs) == 0}
        finally:
            self._touch_presence(account, waiting=0)

    @staticmethod
    async def _send_json(writer: asyncio.StreamWriter, status: int, body: dict[str, Any]) -> None:
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 500: "Internal Server Error"}.get(
            status, "OK"
        )
        raw = json.dumps(body).encode("utf-8")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + raw)
        await writer.drain()


async def _serve_forever() -> None:
    lock = SingleInstanceLock(DEFAULT_RUNTIME_DIR / "broker.lock")
    if not lock.acquire():
        return
    daemon = BrokerDaemon()
    await daemon.start()
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await daemon.stop()
        lock.release()


def main() -> None:
    try:
        asyncio.run(_serve_forever())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
