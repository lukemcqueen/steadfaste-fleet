# Wiring MCP Servers into Claude Code — Portable Config, Identity, Headless Approval

How to make a committed `.mcp.json` serve the SAME governance MCP servers (loop-governance,
review, tasks, executor, agent-bus, fleet-context) on EVERY host — macOS and Linux — and make
them callable in unattended (`claude -p`, gateway, cron) runs.

## Portable `.mcp.json`: `$HOME` resolved at spawn, never a literal home path

Claude Code's `posix_spawn` does **not** shell-expand `~`, and a hardcoded
`/Users/<name>/...` (or `/home/<name>/...`) path in the committed file fixes exactly one host
and breaks every other. ONE committed file serves every host with a `/bin/bash -c` wrapper that
resolves `$HOME` in the child at spawn time (works on both platforms):

```json
"loop-governance": {
  "command": "/bin/bash",
  "args": ["-c", "AGENT_NAME=\"${AGENT_NAME:-$(sed -n 's/^AGENT_NAME=//p' \"$HOME/.steadfaste-fleet/agent.env\" 2>/dev/null | head -1 | tr -d '\\042\\047 ')}\"; export AGENT_NAME=\"${AGENT_NAME:-claude}\"; exec \"$HOME/.steadfaste-fleet/venv/bin/python3\" \"$HOME/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py\" --role loop-governance"]
}
```

Script paths mirror the repo's relative layout (`tools/loop-governance/loop-gov-mcp.py` vs
`scripts/task-mcp.py` / `scripts/executor-mcp.py` / `scripts/fleet-bus-mcp.py`), so one JSON
works on hosts whose deploy trees live at different homes.

## Identity: host-derived, attribution-only, generic fallback

`AGENT_NAME` is **attribution metadata only** — never authorization. Read it from the host's
canonical `~/.steadfaste-fleet/agent.env` at spawn time; fall back to a generic `claude` when
absent. NEVER hardcode another host's agent name into a committed config or installer — docs and
prose use a generic label ("the Claude Code agent"). The only surviving literals are the
negative-assertion tests guarding against regression.

## Headless approval: registered ≠ callable

`claude mcp list` showing a server "connected" does NOT mean an unattended run may call it. A
project-scope server from `.mcp.json` sits at **Pending approval**, and `claude -p` / gateway /
cron runs are DENIED ("Claude requested permissions to use mcp__<server>__<tool>, but you
haven't granted it yet") until `~/.claude/settings.json` contains BOTH:

- `enabledMcpjsonServers`: the 5 server names, AND
- `permissions.allow`: `"mcp__loop-governance"`, `"mcp__review"`, `"mcp__tasks"`,
  `"mcp__executor"`, `"mcp__agent-bus"` (server-level prefixes, not per-tool).

The installer must MERGE these into the existing settings file — load, add keys, write back —
never overwrite (preserve `theme`, `hooks`, other allow rules), back up first (`.bak.mcp-approvals`),
and be idempotent (no duplicate entries on re-run). Test the merge with run1c (existing settings
survive) + run1d (idempotent).

Prove it after the allowlist with a real headless call — `claude -p` one tool (e.g.
check_lock) returning a real payload is the green; a permission-denied line means the approval
half is still missing.

## Verification and known noise

- **`claude mcp list` 6/6 connected is registration, not approval** — the probe above is the
  proof. Same class as "registered transport ≠ works" (see main SKILL.md §12).
- **Multi-scope duplicates are LAYERING, not cleanup targets — never recommend removing a
  scope.** A server defined in BOTH user scope (`~/.claude.json`) and project scope
  (`.mcp.json`) prints "defined in multiple scopes with different endpoints" (OAuth tokens
  are stored per endpoint). Harmless AND load-bearing: USER scope is the only scope a
  headless gateway run can resolve (its `WorkingDirectory` sits outside the repo, so no
  `.mcp.json` is in scope), and PROJECT scope is the intentional per-repo override. Before
  ever suggesting a removal, verify which scope each consumer actually resolves — for
  local stdio servers the warning is cosmetic (no OAuth tokens exist), so removal buys
  nothing and silently breaks the gateway.
- **Gateway path**: the same MCP set serves a CLI-agent gateway (`fleet-gateway-claude.service`).
  After a restart (MainPID + ExecMainStartTimestamp must change), prove end-to-end with a
  one-turn probe THROUGH the gateway backend that calls one governance tool and echoes a marker
  (`MCP-GATEWAY-GOV-OK` rc=0). Gateway config `permission_mode: auto` is what permits unattended
  tool calls.
