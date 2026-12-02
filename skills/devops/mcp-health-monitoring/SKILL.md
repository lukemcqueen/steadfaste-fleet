---
name: mcp-health-monitoring
description: "Probe MCP server health; extend the governance watchdog."
version: 1.0.0
author: Hermes Agent
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [mcp, health, watchdog, governance, monitoring, probe]
    related_skills: [mcp-server-building, fleet-commands, cron-job-management]
---

# MCP Health Monitoring

Detect and diagnose MCP server outages — the class that silently
write-deadlocked the fleet on 2026-08-18 (mcp SDK 2.0 removed the decorator
API; all three fleet servers crashed at import, sessions lost loop-governance
tools, and the enforcer blocked every write because the lock tool lived in the
dead server). The core lesson: **an MCP outage that goes unnoticed is a fleet
outage; the probe below catches the failure class in seconds.**

## When to Use

- MCP tools missing from a session's schema ("governance tools aren't exposed")
- Extending or tuning the fleet's MCP health watchdog
- Writing any health probe / smoke test for an MCP server
- Diagnosing a write-deadlock or "ALL WRITES BLOCKED" state
- Verifying a new MCP server works before registering it

## The Fleet Watchdog (already deployed — extend, don't duplicate)

`agent-mcp-health-watchdog` (no_agent cron, every 5 min, source
`ops/scripts/health/agent-mcp-health-watchdog.py`) probes **every configured
server** in `~/.hermes/config.yaml`:

- **Run the DEPLOYED copy to re-probe immediately** — the deploy flattens the
  repo path to `${FLEET_DEPLOY_HOME}/scripts/agent-mcp-health-watchdog.py`
  (no `health/` segment at deploy home), run with the fleet venv python
  (`~/.steadfaste-fleet/venv/bin/python`). It re-reads config each pass, so a
  `hermes config set` fix is confirmed by the very next run printing the
  recovered notice — no gateway restart needed for the probe itself.

- Spawns each server's configured python → import → `list_tools` → verifies
  required tool names present
- **Binary-CLI servers** (args[0] is a subcommand, not a file — e.g.
  `tirith mcp-server`) get a REAL stdio `initialize` handshake instead;
  `tools/list` is probed opportunistically (resource-only servers that reject
  it with -32601 still pass — the handshake is the health signal)
- Scans `~/.hermes/logs/mcp-stderr*.log` for import-crash signatures
  (watermark-based, catches the 2026-08-18 class on first fresh hit)
- **Severity:** loop-governance / tasks down → CRITICAL "⚠️ GOVERNANCE OFFLINE —
  ALL WRITES BLOCKED" (write-deadlock risk); agent-bus (a.k.a. fleet-bus) down
  → WARNING (no deadlock); unknown servers probed generically at WARNING
- **Strike logic:** 2 consecutive probe failures to alert (transient tolerance),
  hourly re-alert cap, "✅ MCP server recovered" notice when a server passes
  again. State: `~/.steadfaste-fleet/state/mcp-health-state.json`
- **Read-only, lock-free** — it keeps screaming while every session is
  deadlocked, which is exactly when it matters
- Delivers to Telegram home channel; silent when healthy (no_agent watchdog)

**Extending:** add the new server's config key to the `EXPECTED_TOOLS` map with
its severity + required tool names. Servers without a map entry are still
probed (WARNING, non-empty tool list required).

## Probe Recipe (canonical health check)

Catches the real failure class (import crash → no tools) without a full stdio
handshake. Runnable helper: `scripts/mcp-probe.py <server_path>` — invoke it
with the server's OWN python:

```bash
"$SERVER_PYTHON" "$HOME/.hermes/skills/devops/mcp-health-monitoring/scripts/mcp-probe.py" /path/to/server.py
# prints ["tool1","tool2",...] on success; exits non-zero with traceback on crash
```

Requires the server to expose module-level `async def list_tools(ctx,
params=None)` (the mcp 2.0 constructor-API shape) and guard `main()` behind
`if __name__ == "__main__":` so import never starts the stdio server.

The fleet watchdog dispatches automatically: python-script servers use this
import probe; binary-CLI servers (`command` is an executable and `args[0]` is
a subcommand, not a `.py` file) fall back to a real stdio initialize
handshake (`tests/test_mcp_health_watchdog.py` proves both paths — run it
after any probe change).

## Client-Side MCP Outage — OTel namespace-package version skew

**Symptom:** EVERY MCP tool call fails on one host with
`AttributeError: type object 'TraceFlags' has no attribute 'RANDOM_TRACE_ID'` (and the
langfuse `pre_api_request` hook logs `'TraceFlags' object has no attribute
'random_trace_id'`), while `hermes mcp list` shows every server enabled and the
servers' own `mcp-stderr.log` is clean. The MCP *servers* are healthy — the *client*
runtime is broken, so the per-server watchdog (which probes servers) stays green
through this class.

**Cause:** `opentelemetry` is a PEP 420 namespace package, so two site-packages on one
`sys.path` are MERGED rather than shadowed: the env venv's `opentelemetry.trace`
(e.g. api 1.39.1, pulled in by `mcp>=2.0`) answers while a newer tree's
`opentelemetry.sdk` (e.g. 1.45.0, pulled in with the Langfuse Observability plugin —
`langfuse>=4.16` requires `opentelemetry-api>=1.45`) supplies the span code. The older
`TraceFlags` has no `RANDOM_TRACE_ID`, so every span creation raises; `mcp` 2.x wraps
every `tools/call` in a span, so all MCP tools die at once.

**Diagnose (5 min):** list the otel installs on the whole runtime path, not just the
venv — `ls -d <venv>/lib/python*/site-packages/opentelemetry* <shared tools
python>/lib/python*/site-packages/opentelemetry*`. Confirm the merge with
`python3 -c "import opentelemetry; print(opentelemetry.__file__, list(opentelemetry.__path__))"`
(`__file__ is None` = namespace merge across portions) and
`python3 -c "import opentelemetry.trace as t; print(t.__file__, [a for a in dir(t.TraceFlags) if a.isupper()])"`
(only `['DEFAULT','SAMPLED']` = the too-old api). **Repro harness:** append the other
site-packages to `sys.path` AFTER the venv, `set_tracer_provider(TracerProvider())`,
then enter `mcp.shared._otel.otel_span("x", kind=SpanKind.CLIENT)` — it raises the exact
AttributeError. Static grep cannot find the culprit: the symbol exists only in the newer
tree, never in the failing environment.

**Fix:** align the versions — `uv pip install --python <venv>/bin/python3
"opentelemetry-api==<the sdk's version>"` (safe: `mcp` only needs
`opentelemetry-api>=1.28`). Verify with the repro (`SPAN OK`), a real
`mcp.client.stdio.stdio_client` `tools/call` against the server, then a live
`hermes -z` session calling the tool. A plain `hermes pm sync` can re-resolve the venv
back to the pinned older api and re-break it — the durable fix is upstream (plugin
installs must not skew otel across site-packages on one `sys.path`); re-pinning locally
is interim only.

**Ready-made tools:** `scripts/otel-version-skew-probe.py` runs the whole check on the
current interpreter (portions, both versions, `TraceFlags` members; exit 1 = skew) and
prints the align command — run it with the venv/interpreter that serves the MCP client.
This class is no longer doc-only: `agent-mcp-health-watchdog.py` runs the probe every
5 min under each agent-runtime interpreter (`~/.steadfaste-fleet/venv`, then
`~/.hermes/hermes-agent/venv`, then
`~/.hermes/installs/*/environments/*/venv`, bounded to 4) and raises **GOVERNANCE
OFFLINE — ALL WRITES BLOCKED** after 2 consecutive fails, with the align command, then
a `✅ otel runtime recovered` notice once the pair agrees again (no probe on the host ⇒
an "UNVERIFIED" warning, never silence). That is the check the per-server probes above
cannot give you: they stay green throughout this class.
The captured diagnosis, repro and three-layer verification for the 2026-10-06 moses
incident are in `references/otel-skew-incident-2026-10-06.md`.

- **Every MCP server command must be an ABSOLUTE PATH — the gateway daemon runs under launchd's minimal PATH (`/usr/bin:/bin:/usr/sbin:/sbin`).** A bare-name command (`command: uvx`) is unresolvable there, so the server fails to spawn in the gateway AND the watchdog's own probe reproduces the same failure — "cannot execute uvx: [Errno 2] No such file or directory" (measured: `time` server, 2026-12-01, cycle #10682). The fleet surface (`install-hermes-mcp.sh` + `mcp-surface.inc.sh`) pins every fleet server to the absolute fleet-venv python — that is WHY fleet-owned servers never hit this. A host-local/third-party server added via `hermes mcp add` gets whatever command the user typed; the fix is `hermes config set mcp_servers.<name>.command /abs/path/to/bin` (sanctioned route, never a raw config.yaml write), then verify with the watchdog itself — it re-reads config each run and prints "MCP server recovered". The same class killed `agent-mycortex-sync` (bare `docker` in a cron): any binary a cron/gateway spawns must resolve by absolute path, never by PATH.
- **Fleet-registration vs host-local is a SCOPE decision, and the absolute-path rule applies to both.** Fleet-owned servers (fleet-context, agent-bus, tasks, executor, loop-governance, review) belong in `mcp-surface.inc.sh` — that gives them the pinned interpreter, deploy-map, and doctor coverage. A third-party utility that is NOT a fleet python script (e.g. `mcp-server-time` via uvx) cannot live in the surface format; the pattern for it is an explicit registration block in `ops/scripts/fleet-update.sh` that resolves an ABSOLUTE binary path (PATH then known locations), registers via `printf 'y\n' | hermes mcp add <name> --command <abs> --args …` if absent, and repoints a stale bare-name registration in place with `hermes config set mcp_servers.<name>.command <abs>` (non-interactive, sanctioned). `time` is fleet-owned this way (2026-12-01): the block sits after the loop-governance/review block and the watchdog `EXPECTED_TOOLS` map entry makes it a MANAGED WARNING server reported by name, never "(unmanaged)". A host-local personal server (e.g. `verse-of-the-day` = `uv run --directory ~/Developer/AI/mcp/…`) stays out of the fleet by design. Whatever the registry, the command field must be absolute.

## Pitfalls

- **HOME/cwd sensitivity (false negatives):** servers resolve `~/hermes-*`
  paths via `Path.home()` at import. Probing under a different HOME or a bare
  subprocess env fails with `ModuleNotFoundError: No module named
  'hermes_models'` while the server is perfectly healthy. Run probes with the
  user's real HOME and `cwd=HOME` to mirror the gateway's spawn environment.
- **Watermark must persist on first sight:** `offset = offsets.get(path, size)`
  then `if size == offset: continue` never stores the offset → the scan
  re-initializes every run and never fires. Correct: `offset = offsets.get(path);
  if offset is None: offsets[path] = size; continue`.
- **Verify tool NAMES, not "spawned ok":** a server can import cleanly yet lack
  enforcement-critical tools. Check the required-name list (e.g. for
  loop-governance: `begin_change`, `end_change`, `check_lock`).
- **Presence is not wiring — a name can match a FILENAME.** A "configured" check
  that looks for the server's NAME anywhere in `config.yaml` gives a false PASS:
  the name also occurs in the args path (`fleet-bus` inside `fleet-bus-mcp.py`),
  so a registration pointing at a missing venv, wrapper or script reads healthy
  while its tools never load. Audit by resolving the registered COMMAND and ARGS
  and checking those paths exist. Keep the expected-name map in ONE place (the
  doctor's map and the auditor's map are pinned equal by a test) so a rename can
  never split them — and remember `hermes mcp` has `add/remove/list/test/`, no
  `update`; a wrong interpreter is fixed by `remove` then `add`. Full decision
  table: `references/mcp-registration-runbook.md`.
- **`hermes mcp add` is INTERACTIVE — an unanswered prompt leaves the server UNREGISTERED.**
  It enumerates the server's tools and asks `Enable all N tools? [Y/n/select]`; with stdin
  closed (`< /dev/null`, a cron, any non-TTY runner) it reads EOF and prints `Cancelled.`, so
  the entry is never written — while the `hermes mcp remove` that preceded it already
  succeeded. A remove-then-add loop run non-interactively therefore strips every server it
  touches and leaves `mcp_servers:` EMPTY, with both commands exiting 0. Answer the prompt on
  stdin (`printf 'y\n' | hermes mcp add <name> --command … --args …`), back the config up
  first, and verify by reading the resulting block plus the wiring audit — never by exit code.
  Recipe: `references/mcp-registration-runbook.md`.
- **`hermes mcp remove` is INTERACTIVE too — driving it from a subprocess/execute_code times out.**
  It prompts `Remove server 'X'? [Y/n]` and waits on stdin; a runner that passes no input blocks
  until its own timeout fires (the remove does NOT complete). Feed the answer the same way as
  `add`: `printf 'y\n' | hermes mcp remove <name>` (or `timeout 90 …` so a mistaken assumption
  about interactivity fails fast). Then `hermes mcp add` with its own `printf 'y\n'`. Verify by
  reading the resulting config block back, not by exit code.
- **A check that cannot RUN must not look like a passing check.** If the loader
  that pulls in the auditor fails (missing file, syntax error), a bare
  `except: pass` that sets the auditor to `None` removes the check entirely and
  the run reads green — the same false-pass class. Emit an explicit
  "unavailable — COULD NOT VERIFY" finding naming the missing piece.
- **args[0] may be a subcommand, not a script (false-positive loop, 2026-08-18):**
  binary-CLI servers (e.g. `tirith mcp-server`, `python -m module`) have a
  non-`.py` args[0] — treating it as a script path failed with
  `script not found: mcp-server` every 5 min and alerted hourly while the
  server was perfectly healthy. The dispatcher now routes non-`.py` args to a
  real stdio handshake. Never `os.path.exists(args[0])` as the sole check.
- **Resource-only servers must pass the stdio probe:** `tools/list` errors
  (-32601) are normal for them; the initialize handshake (serverInfo) is the
  health signal. Don't fail a server whose tools/list is unsupported.
- **Respect `enabled: false`** and only probe servers actually configured on
  that host (loop-governance is orchestrator-only — a non-orchestrator without
  it must NOT false-CRITICAL).
- **Log-rotation:** a rotated/shrunk mcp-stderr log resets the watermark
  without alerting — the probes cover the gap.
- **An import failure is not proof of ABSENCE — print the traceback and the resolved path.**
  A venv can fail `import mcp` while the distribution IS installed: the module resolves out
  of a DIFFERENT interpreter's `site-packages` sitting on `sys.path` (a managed install
  environment, a merged namespace package) and dies on an ABI/binary mismatch —
  `ModuleNotFoundError: No module named 'pydantic_core._pydantic_core'` is this shape, not an
  uninstalled package. Installing the "missing" requirement then changes nothing, and the
  operator repeats the same install. A probe or repairer that reports only "cannot import"
  hides the one decisive fact: emit the exception AND the module's `__file__` / `__path__`, so
  the wrong-tree resolution is visible in the output. Same family as the otel skew above —
  two trees answering one import — so reach for that diagnosis first, and check the
  interpreter's own version against the tree it is loading from.

## Pitfalls

- **ORCH_ONLY MCP entries on a non-orchestrator host are DURABLY ABSENT — "deliberately retained" is not a stable state.** `install-hermes-mcp.sh` `cleanup_stale_orchestrator_entries()` removes both `agent-bus` and `executor` from `hermes mcp list` / config.yaml on EVERY non-orch fleet-update (`stale_services=("agent-bus" "executor")`). So an entry you choose to keep on a worker host is silently reverted by the next deploy, and the doctor keeps WARNing it (ORCH_ONLY check keys on block PRESENCE, not `enabled:`). The durable resolution is full removal (`hermes mcp remove <name>`) — that IS the deploy-invariant state — not `enabled:false` (which silences the watchdog but leaves the doctor WARN + a phantom the deploy cleans anyway). Verify an absent-from-config state is the one `mcp_wiring.py` / `install-hermes-mcp.sh` converge to before assuming a kept entry sticks. (Titus 2026-11-23, from a pro review of removing a broken `executor` entry.)
- **The watchdog has NO `--once` flag** — `agent-mcp-health-watchdog.py` has no argparse; `main()` takes no args and the script is single-pass by construction. A `python3 ... --once` invocation is silently accepted (token ignored) and just does the ordinary one pass. When you report a diagnostic run, name it the default single-pass run, not a "`--once` mode". "No output, exit 0" is still valid evidence — the flag label is the only inaccuracy.

## Fail-Loud Design Principles (from the 2026-08-18 party)

- **Detect first, prevent second.** A watchdog that proves "governance is
  alive" every 5 min is the highest-value change; update-path pre-flight is the
  second layer. See `docs/elicit/2026-08-18_governance-fail-loudly-party.md`.
- **Gateway restart does NOT recover an import-crash class.** MCP servers spawn
  per gateway; a deterministic import crash respawns identically. Recovery
  requires code fix → deploy → restart. Auto-restart only helps transient
  spawn failures — don't build it as the first-line mechanism.
- **2-strike + cooldown:** alert on the 2nd consecutive failure, re-alert at
  most hourly — loud without alert storms (288/day is noise, not alarm).
- **Read-only watchdog:** the probe must never need a governance lock, or it
  dies in the exact deadlock it exists to report.

## Verification

- Healthy config → watchdog exits 0 with empty output (silent)
- Fault injection: point a test config at a server using the removed decorator
  API → 2nd run emits the CRITICAL alert with the actual `AttributeError`
- Append a crash signature line to a fresh mcp-stderr log → immediate alert
- Fix the server → next run emits the RECOVERED notice
- Test with fake HOME to prove the probe's HOME-sensitivity is handled
