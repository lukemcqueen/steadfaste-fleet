# mcp-health: time server uvx PATH fix — evidence (2026-12-01)

Cycle: #10682 (fix), #10685 (evidence commit). Operator report: "seeing a lot
of this" — cron:agent-mcp-health-watchdog, "MCP server down (non-critical):
time (unmanaged), cannot execute uvx: [Errno 2] No such file or directory",
Since 16:48 KST (consecutive fails: 106).

## Root cause

`~/.hermes/config.yaml` `mcp_servers.time.command` was the bare name `uvx`.
The Hermes gateway daemon runs under launchd's minimal PATH
(`/usr/bin:/bin:/usr/sbin:/sbin`) — no `$HOME/.hermes/bin`, where the
`uvx`/`uv` CLI lives. So the gateway could never spawn the `time` server, and
the watchdog's own probe (which spawns the configured command as-is) failed
identically every 5 min for 106 consecutive ticks. Its sibling `tirith` used
an absolute path (`$HOME/.hermes/bin/tirith`) and was healthy — the
bare-name command was the only difference.

## Fix

`hermes config set mcp_servers.time.command $HOME/.hermes/bin/uvx`
(the sanctioned route — never a raw config.yaml write). The `time` entry now
matches the `tirith` pattern:

```yaml
mcp_servers:
  time:
    command: $HOME/.hermes/bin/uvx
    args:
      - --with
      - mcp<2
      - mcp-server-time
    enabled: true
```

## Verification (exact cron/gateway environment)

1. Watchdog run under launchd-minimal PATH (env -i, no $HOME/.hermes/bin
   on PATH):
   `env -i HOME=<home> PATH=/usr/bin:/bin:/usr/sbin:/sbin \
    <deploy-home>/venv/bin/python3 \
    <deploy-home>/scripts/agent-mcp-health-watchdog.py`
   → stdout empty (silent = healthy), `WATCHDOG_EXIT=0`.
   First run after the config change printed:
   `✅ MCP server recovered: time (unmanaged) — back online (was down since 16:48 KST)`.
2. `hermes mcp list` resolves the absolute path:
   `time   $HOME/.hermes/bin/u...   all   ✓ enabled`.
3. The watchdog re-reads `~/.hermes/config.yaml` every run, so the next
   scheduled tick (every 5 min) stays silent; no gateway restart needed for
   the probe to clear, and the config loader re-reads on each connect pass so
   newly-spawned `time` sessions use the absolute command.

## Lesson

Every MCP server command must be an ABSOLUTE PATH — the gateway daemon runs
under launchd's minimal PATH. Same class as `agent-mycortex-sync` (bare
`docker` in a cron): any binary a cron/gateway spawns must resolve by
absolute path, never by PATH. Recorded in the `mcp-health-monitoring` skill.
