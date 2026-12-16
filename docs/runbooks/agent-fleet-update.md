# Agent Fleet Update — the Two Paths That Must Both Work

**Audience:** any fleet agent (moses, esther, joseph, gisu, kustos, titus) and the operator.
**Scope:** updating a host's `steadfaste-fleet` checkout and deployment on operator request.

There are exactly two sanctioned ways an agent updates its fleet. Both must work on every
host, on direct operator request **and** on orchestrator dispatch. The governance lock is a
**normal, satisfiable step** in path A — never a wall that forces punting to an orchestrator.

---

## Path A — Direct operator request (agent-governed)

The operator asks *you* directly (e.g. "pull latest fleet and update"). You are expected to
perform the update yourself, through the governance ceremony. Do **not** defer to an
orchestrator.

1. **Load the always-section skills** (gate 1 of the enforcer) — one batched turn of
   `skill_view` calls. Loads persist for the session; reload only when the enforcer says the
   proof is stale.
2. **Open a governance lock:**
   `mcp__loop_governance__begin_change(task_id="fleet-update", description="operator-requested update")`
3. **Pull + update:**
   `git pull --rebase origin main && bash ops/scripts/fleet-update.sh`
   (`--rebase`, never merge commits — the fleet integration rule.)
4. **Verify:** fleet-update runs the doctor; confirm **0 FAIL** before closing.
5. **Close:**
   `mcp__review__feedback_accept(task_id="fleet-update", note="verified: 0 FAIL")`
   then `mcp__loop_governance__end_change(task_id="fleet-update")`

If the enforcer blocks a step, **read the block message — it IS the procedure** (it spells
out the exact calls). The `GOVERNANCE LOCK REQUIRED` message includes this sequence verbatim.

### When the direct path genuinely cannot proceed

Only two situations justify escalating to an orchestrator instead of doing the update:

- **`begin_change` is not in your tool list at all.** The MCP server isn't wired for your
  harness (host setup problem, not governance). Run `fleet install <your-harness>` (re-wires
  it), then `fleet mcp verify` (lock-free; it checks the deployed surface, NOT your harness's
  registration — use your harness's own list, e.g. `claude mcp list`, for that). If that does
  not fix it, report to your orchestrator; never hand-write a lock file. steadfaste-tui is not
  wireable yet: report to your orchestrator. (Hermes: the hermes integration runs
  `hermes mcp add` for you.)
- **No session id reaches the enforcer** — the block message says so explicitly ("Report
  this exact message to your orchestrator").

Anything else — skills stale, no lock yet, dirty working tree (`git status` shows changes:
stash or commit them first) — is normal friction you resolve, not an obstacle to report.

---

## Path B — Orchestrator dispatch (UPDATE_REQUEST)

An orchestrator (moses/esther) sends an `UPDATE_REQUEST` over the agent bus. The host's
message handler (`ops/scripts/agent/commands.py` → `handle_update`) runs the update as a
**plain subprocess** — `git pull` + `fleet-update.sh` + doctor — which is **not** the gated
agent-tool path, so **no governance lock is needed** for it. It reports back via
`UPDATE_RESULT`. You never refuse this path on governance grounds.

---

## What the fleet does for MCP (lock capability)

The MCP surface belongs to the fleet; each harness is one integration. Every
`fleet-update.sh` write run and every `fleet install` writes the deployed surface to
`~/.steadfaste-fleet/mcp/servers.json`; `fleet mcp list` shows each server, its script and
whether it resolves, and `fleet mcp verify` exits non-zero when the manifest, a script or
the interpreter is missing (it reads files only and takes no lock). Each harness adapter
(`fleet install <harness>`, also run by the update's harness loop) registers the surface
through that harness's own API, including **both** role-distinct loop-gov servers from the
immutable deployed copy (`$FLEET_DEPLOY_HOME/tools/loop-governance/loop-gov-mcp.py`):

- `loop-governance` (`--role loop-governance`) — lock lifecycle: `begin_change`,
  `end_change`, `check_lock`
- `review` (`--role review`) — scoring/re-review only, no lock authority

If your harness shows neither (or only one), run `fleet install <your-harness>` and then
`fleet mcp verify`. Hermes: the hermes integration runs `hermes mcp add` for you.

Hosts deployed before the manifest existed show the doctor's `servers.json` FAIL until
their next `fleet update` writes it. That is expected; the next scheduled update clears it.

---

## Rules that never change

- NEVER hand-write a lock file under `~/.steadfaste-fleet/state/` — a fabricated lock is a
  governance violation and is audited.
- NEVER weaken the gate to make the path easier — the ceremony is the point.
- macOS hosts (titus): the same flow applies; no GNU-only commands are required.

---

## Claude Code auto-mode rules: keep repo specifics in project scope

Claude Code's auto-mode checker reads `autoMode.environment` from `~/.claude/settings.json`.
That file is **user scope**: its entries describe every repo on the host. Keep them
repo-neutral (organization, secrets handling, network posture, tooling). Entries that name
one repo, such as its path (`/Users/<user>/<repo>`, `/home/<user>/<repo>`) or its remote
(`github.com:<owner>/<repo>`), belong in **that repo's** `.claude/settings.local.json`
(project scope; the global gitignore keeps it out of commits).

The doctor's `Claude auto-mode scope` check WARNs when user scope names a repo path or
remote, and SKIPs when there is no `~/.claude/settings.json` or no `autoMode` key. It is
read-only and never auto-fixed: these are the checker's own rules, and the operator moves
entries by hand on each host.
