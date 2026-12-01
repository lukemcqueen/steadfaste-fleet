# verse-of-the-day MCP — bare `uv` command fixed (2026-12-01)

## Symptom
`agent-mcp-health-watchdog` alert (every 5 min):
```
⚠️ MCP server down (non-critical): verse-of-the-day (unmanaged)
  cannot execute uv: [Errno 2] No such file or directory: 'uv'
Since: 16:42 KST (consecutive fails: 26)
```

## Root cause
`mcp_servers.verse-of-the-day.command` was the bare name `uv`. The gateway
daemon runs under launchd's minimal PATH (`/usr/bin:/bin:/usr/sbin:/sbin`),
which does not include the user's PATH, so a bare-name command can never
spawn — same class as the `time` MCP server fix (cycle #10682,
mcp-time-uvx-path evidence, 2026-12-01). A gateway restart alone cannot fix
it: the restart respawns the same bare `uv` command against the same minimal
PATH.

## Fix (sanctioned route — `hermes config set`, never a raw config.yaml write)
```
hermes config set mcp_servers.verse-of-the-day.command <HOME>/.hermes/bin/uv
```
Result: `mcp_servers.verse-of-the-day.command = <HOME>/.hermes/bin/uv`
(args unchanged: `run --directory <HOME>/Developer/AI/mcp/mcp-verse-of-the-day python index.py`).

## Verification
1. Binary resolves: `<HOME>/.hermes/bin/uv --version` → `uv 0.11.19`.
2. Server spawns with the absolute path (25s timeout run):
   only a pyproject deprecation warning, no `uv` not-found error, exit 0.
3. Watchdog re-run (it re-reads config each pass):
   ```
   ✅ MCP server recovered: verse-of-the-day (unmanaged) — back online (was down since 16:42 KST)
   ```
   exit 0.

## Scope note
verse-of-the-day is a HOST-LOCAL personal server (`uv run --directory
~/Developer/AI/mcp/mcp-verse-of-the-day`), deliberately outside the fleet
surface per mcp-health-monitoring skill. The fix is host-local config only;
no repo change. The absolute-path rule applies to every MCP server command,
fleet-owned or host-local.
