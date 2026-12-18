# Persistent Multi-Account Broker (`mcp-servers/broker`)

Localhost HTTP broker (`daemon.py`) + per-instance stdio MCP shim (`shim.py`) for coordinating 1 Claude Code instance (`ORCH_ACCOUNT=code`) and N Claude Desktop chat instances (`ORCH_ACCOUNT=user1..user5`).

## Key Properties
- **127.0.0.1 only** with random bearer token stored in `%LOCALAPPDATA%\claude-broker\broker.json`.
- **Single-instance lock** (`broker.lock`) prevents duplicate daemons.
- **SQLite (WAL)** live message store with 60s debounced JSON export to `orchestrator-state/messages/<thread>/<id>.json`.
- **HEAD-safe per-account git commits** to `refs/heads/acc/<account>` using a temporary `GIT_INDEX_FILE` + `commit-tree` + `update-ref` (never touches `HEAD` or working tree).
- **Progress-heartbeated `wait_for_message`**: 15s slices with `ctx.report_progress(...)` up to 600s.
- **Windows toast alerts** for idle chat accounts (`waiting=0`, 120s cooldown per account). Never starts `claude -p`.

## Claude Code Registration
```powershell
claude mcp add broker -e ORCH_ACCOUNT=code -- F:\Aaradhya-Dev-Tamrakar\Claude-Desktop\.venv\Scripts\python.exe F:\Aaradhya-Dev-Tamrakar\Claude-Desktop\mcp-servers\broker\shim.py
```
