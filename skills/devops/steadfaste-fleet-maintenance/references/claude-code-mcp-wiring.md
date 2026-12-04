# Claude Code MCP wiring (fleet coding agents)

How the Claude Code harness gets its governance/bus MCP tools on any fleet
host, why a tracked .mcp.json silently breaks non-authoring hosts, and the
repair/guard mechanisms that keep every agent wired.

## Registration is USER SCOPE — the project file is secondary

- Canonical registration: `install-claude-governance.sh` writes the five
  governance servers (loop-governance, review, tasks, executor, agent-bus)
  into `~/.claude.json` `mcpServers` at USER scope with absolute
  `$HOME`-expanded paths — one registration, every repo, any host.
  Set `AGENT_NAME=<host>claude` (e.g. mosesclaude) so governance cycles
  attribute to the right agent; the installer also merges a skill-load
  hook into `~/.claude/settings.json`.
- `install-claude-mcp.sh` registers fleet-context + agent-bus the same way
  (the claude-code harness surface per `ops/install/harnesses/registry.yaml`).
- The repo's tracked `.mcp.json` (project scope) is host-agnostic: every
  server command is `/bin/bash -c` with `$HOME` and `${AGENT_NAME:-...}`
  expanded by BASH at runtime (bash reads `agent.env`, falls back to
  'claude'). One file works on macOS and Linux.

## Claude Code interpolates NOTHING in command/args — the core trap

- Values go to posix_spawn verbatim: no `~`, no `${VAR}`. A tracked file
  with ONE host's absolute paths ENOENTs on every other host. Measurement:
  `docs/evidence/mcp-no-interpolation-2026-12-04.txt` (a ${HOME} probe
  displays literally, never expanded).
- PROJECT scope SHADOWS user scope for same-named servers: a broken
  project file silently replaces good user-scope registrations. Symptom:
  a claude bot that answers turns but "has no begin_change/end_change".
- `/bin/bash -c` wrappers are the sanctioned portability mechanism (bash
  does the expansion at runtime) — use them for any tracked MCP file.

## Headless approval — enabledMcpjsonServers + permissions.allow

An unattended claude run (gateway bot, cron, `-p`) cannot click through
MCP approval prompts; without these every governance tool call sits at
"Pending approval" forever:
- `~/.claude/settings.json`: `enabledMcpjsonServers` = the five server
  names (project servers NOT listed are not loaded), and
  `permissions.allow` = `mcp__<name>` for each. The installer writes both.

## Repair + guard mechanisms (defense in depth)

- `install-claude-governance.sh` repair step: scans the checkout's
  `.mcp.json`; any server whose absolute command/arg path does not EXIST on
  this host (full path — not just the top-level dir) is disabled
  per-project via `disabledMcpjsonServers` in `~/.claude.json` so user
  scope wins. Idempotent; a MALFORMED repo file FAILS the install (exit 1,
  stderr ERROR) — the broken file can still shadow, so silence would leave
  the agent broken. `MCP_REPO_ROOT` is overridable for hermetic tests.
- Doctor check `MCP server paths` (`fleet_doctor/mcp_names.py`): FAILs any
  dead command/arg path across claude user scope, the repo `.mcp.json`, and
  pi's `~/.pi/agent/mcp.json`; an existing-but-unreadable config is a WARN.
  This catches pre-rename stale entries (e.g. `cortex-context-mcp.py` after
  the fleet-* rename) that silently load nothing.

## Verify a claude bot's MCP, honestly

- `claude mcp list` (from the repo dir) launches every server — Connected
  vs ENOENT is the truth. The journal's "menu published (N commands)" line
  proves token+poller only, NOT a human round-trip; the bot pairs only when
  a human messages it (no pairing file exists until then).
- `ops/scripts/fleet_gateway/slash_parity_evidence.py --config
  ~/.steadfaste-fleet/gateway-claude.yaml --chat <id>` is the live-agent
  acceptance check (real claude backend, stub transport) — the strongest
  runnable proof short of a real Telegram message.

## Test fixtures for foreign paths

A test needing a "path that doesn't exist" should use a top-level dir that
exists nowhere (e.g. `/nonexistent-home`), NOT a `/Users/<name>/...`
literal: the PII guard refuses real-ish absolute home paths in writes, and
a /Users fixture breaks on macOS test hosts where /Users exists.
