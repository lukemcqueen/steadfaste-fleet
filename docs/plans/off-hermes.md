# Plan — no fleet component depends on the Hermes agent

> Status: PROPOSED (2026-12-10). Extends `docs/design/component-hermes-separation.md`
> and widens its scope: the 2026-09-30 scope excluded replacing the runtime.
> Operator direction (2026-12-10): fully off Hermes agent dependencies; behaviour
> applies to any agent registered with the fleet.

## Goal and meaning
Uninstalling Hermes from any host breaks nothing the fleet does. Hermes may stay
registered in `ops/install/harnesses/registry.yaml` as one optional agent, equal to
the others. Anything agent-specific is declared in that registry, never hard-coded.

## Where it stands (measured on this branch)
Done: import seam (S1); script-only cron jobs run without Hermes (S2a); standalone
fleet-gateway with pluggable backends (S2b, one slice pending); commit-scope guard
reads its agent list from the registry.

Still depending on Hermes (files under ops, mcp-servers, core, plugins, config;
evidence and offline excluded; one file can appear in several rows):

| Dependency | Files |
|---|---|
| Hermes cron scheduler | 46 |
| Hermes venv / install tree as interpreter | 37 |
| Keys in `~/.hermes/.env` | 30 |
| `~/.hermes/skills` | 23 |
| `~/.hermes/config.yaml` | 22 |
| SOUL.md | 17 |
| Hermes plugin directory | 11 |
| Hermes session store | 10 |
| Hermes gateway / chat commands | 10 |

Also: the governance enforcer (3730 lines) runs inside the Hermes process; 12 of 73
cron jobs need a model and so need an agent to run them; the orchestrator hosts run
on Hermes; our own modules are still imported as `hermes_tz/paths/models` (33 sites).

## Phases (each ships alone, with its own review and rollback = revert)
0. **Ratchet and a Hermes-less run.** A test counts Hermes references per row above
   and fails if any count rises. Because a rename can lower a count without removing a
   dependency, it is paired with a run in a container that has no `~/.hermes` and no
   hermes binary (timers, gates, bus, gateway smoke checks). Each phase must turn its
   rows green there, not only lower the count.
1. **Interpreter, keys, config.** One resolver in `fleet_lib`: interpreter from
   `FLEET_PYTHON`, keys from `~/.steadfaste-fleet/.env`, model settings from the
   fleet's own file. fleet-update copies missing keys across once (never overwrites,
   never prints a value). Hermes locations are read only as a fallback during this
   phase and removed at its end. While both exist the fleet file wins, the doctor warns
   when the two differ (names only), and the new file is mode 0600.
2. **Enforcer.** Execute the existing reviewed plan
   `docs/plans/hermes-governance-adapter.md`: the decision lives in the fleet; each
   registered agent has a thin adapter that fails closed. The registry records which
   agents have a pre-tool hook; those without one are listed as ungated, not silently
   blocked or silently allowed. The new decision runs in shadow beside the Hermes
   enforcer before cutover.
3. **Model-driven cron jobs.** The registry gains a `run:` command per agent (a
   one-shot prompt). The existing manifest-generated timers invoke it; a host names
   its default agent in `agent.env`. Move one low-risk job first; a Hermes cron entry
   is removed only after its replacement has run successfully once. Before that, list
   what Hermes cron provides (delivery to chat, memory context, skills, overlap lock,
   timeout, cost cap) and how each is replaced. Only `status: shipped` agents qualify.
4. **Skills, instructions, sessions.** Deploy to a fleet-owned location and link each
   registered agent's directory to it, checking per agent that the format is read.
   Move the Hermes plugins (the 11-file row) to that location or retire them. Moving
   SOUL.md into every agent's instructions changes persona and needs operator approval.
5. **Orchestrators.** Point fleet-gateway at another registered backend, one host at
   a time, the other staying on Hermes until the first has run a week. Roll back on a
   missed or duplicated reply, a failed scheduled job, or a gate that stops answering.
   While any host runs Hermes its registry `process:` entry stays.
6. **Proof.** Stop Hermes on one host in an announced window: timers, gates, bus and
   gateway still work. Then remove the fallbacks and rename the `hermes_*` modules.

## Decisions for the operator
- Which registered agent runs model-driven jobs by default, per host role.
- Whether SOUL.md persona text applies to every agent.
- Whether Hermes stays installed as an optional agent (assumed above).

## Known limits
- Counts are text matches, not a dependency graph; phase 0 refines them.
- Nothing here was tried with Hermes stopped.
