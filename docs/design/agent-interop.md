# Agent interoperability — the abstraction layer

> **Standing constraint (Luke, 2026-10-02):** *"fix things for interoperability
> with different coding agents. always be thinking this."* Treat any agent-facing
> capability as something **N heterogeneous coding agents** will consume — Pi,
> Hermes, Claude Code, Codex, steadfaste-tui, and whatever appears next.

Why a written contract: the failure is not "no design", it is **each host
growing its own version** of the same capability. That is exactly what happened
here — `mem_context` existed in both the Hermes plugin and the MCP server, so
whichever the runtime resolved, the other **silently did not exist**. An agent
diagnosed "memory is broken", fell back to raw SQL, and reported the backend as
the working path.

---

## The three layers

```
   ┌─────────────────────────────────────────────────────────────┐
   │ CONTRACT   ops/services/mycortex-mem/context_tools.py        │
   │            TOOLS (metadata) · HANDLERS (behaviour)           │
   │            dispatch(name, args) -> JSON string               │
   │            Never raises · never host-specific                │
   └───────────────▲─────────────────▲─────────────────▲─────────┘
                   │                 │                 │
        ┌──────────┴──────┐ ┌────────┴───────┐ ┌───────┴──────────┐
        │ ADAPTER: MCP    │ │ ADAPTER: CLI   │ │ ADAPTER: plugin  │
        │ MCP-native      │ │ anything that  │ │ Hermes Memory-   │
        │ harnesses       │ │ shells out     │ │ Provider         │
        └─────────────────┘ └────────────────┘ └──────────────────┘
           Hermes, Claude     Pi (+ any)         Hermes
           Code, Codex
```

- **CONTRACT** — one module, host-neutral. It may not import a harness.
- **ADAPTER** — per host, thin, **no semantics of its own**. It converts the
  host's calling convention to `dispatch()` and nothing else.
- **HOST-LOCAL EXTRAS** — allowed only when a capability is *inherently*
  host-bound, and they must say so. Today there is exactly one:
  `mem_reasoning` needs the host's own LLM, so it lives in the Hermes adapter and
  is explicitly excluded from the contract.

**A new host means a new ADAPTER, never a new implementation.**

---

## The rules (each one is a bug we actually hit)

1. **One implementation per capability.** Two implementations of one tool *name*
   is worse than none: the runtime silently picks one and the other becomes a
   phantom. Enforced by test.
2. **The contract may not import a harness.** If it needs Hermes, the capability
   is not host-neutral yet — either extract it or declare it a host-local extra.
3. **Schemas are derived, never hand-written.** A hand-written schema list *is* a
   second definition, and it drifts the moment either side changes.
4. **Report failure loudly; never substitute a fallback implementation.** A
   fallback is how the duplicate surface starts. Fail-open is for *availability*
   ("carry on without memory"), never for *semantics*.
5. **`dispatch()` must not raise.** A host must not die because the store is
   unreachable. It returns a message the host can ignore.
6. **Identity is resolved in ONE place** (`args → env → git`), so a session
   written by one host is restorable by another.
7. **Verify the host's own API before writing its adapter** — never infer it.
   Pi's first adapter failed twice *silently*: the handler's first parameter is
   the event (not a ctx), and injection is the return value (not a ctx method).
8. **Never let the model own a lifecycle guarantee.** The trigger (`turn_end`,
   a stop hook, a cron) belongs to the host. "Remember to save" is not a
   mechanism.

---

## Adding a coding agent (the checklist)

```bash
# 1. Declare it — the registry is the single source
fleet harness add <name> --layer mcp|cli-extension|cli-hook|none --surface '<what you wire against>'
#    (or: python3 ops/install/harnesses/generate-harnesses.py --add … ; fleet harness drives it)
# 2. Fill in why / install / verify in registry.yaml, then:
python3 ops/install/harnesses/generate-harnesses.py && \
python3 ops/install/harnesses/generate-harnesses.py --check
# 3. Wire a project to it (one command, no hand-typed tool list)
fleet harness install <name> --dir <project>
```

Then, for a **new** capability (not just a new host):

| Step | Do |
|---|---|
| 1 | Implement it **once** in the contract, with metadata in `TOOLS` |
| 2 | Wire every existing adapter to it — helpers: MCP + CLI + plugin |
| 3 | Add it to the Pi extension's `registerTool` list |
| 4 | Prove it from **two different hosts** before claiming interop |
| 5 | Add the drift guard (below) in the same cycle |

### Codex adapter notes

The Codex CLI adapter is `ops/scripts/install/install-codex-mcp.sh`. It uses
Codex's own `codex mcp add`, `codex mcp list --json`, and `codex mcp get --json`
commands; it does not edit `~/.codex/config.toml`. It projects the shared
context MCP surface and role-separated `loop-governance` / `review` servers.
`fleet-update.sh` runs it alongside the other presence-gated harness adapters.
Codex skills are published through the shared `~/.agents/skills` deployment
surface (Codex's documented skill path); the registry mapping is covered by
`tests/test_codex_integration.py::test_codex_registry_declares_context_governance_and_deployed_skills`,
and publishing by `tests/test_agent_skills_publish.py::test_root_mode_publishes_a_pointer_plainly_visible`.
See the Codex docs at
https://learn.chatgpt.com/docs/extend/mcp?surface=cli,
https://learn.chatgpt.com/docs/build-skills, and the pinned Codex CLI source for
`mcp list/get --json` shapes and `mcp add` syntax:
https://github.com/openai/codex/blob/88abbf58cec9843a7cebe250d71146314ebbcf1a/codex-rs/cli/src/mcp_cmd.rs.

Codex sets `CODEX_SESSION_ID` for its own process, but does not forward it to
MCP children by default; its `mcp add --env` value is static. Until a dynamic
session-id adapter is tested, Codex therefore resolves to the safe
per-repository/shared identity, not a unique session identity. The shared fallback
is covered by `tests/test_harness_session_id_env.py::test_no_env_falls_back_to_the_per_repo_file`;
the adapter's no-static-pin behavior is covered by
`tests/test_codex_integration.py::test_codex_installer_adds_missing_servers_and_is_idempotent`.
The installer also refuses to overwrite a conflicting existing server; this is
covered by `tests/test_codex_integration.py::test_codex_installer_refuses_incompatible_existing_registration`.

**If the capability cannot be host-neutral** (it needs a specific harness's
runtime), ship it as a **declared host-local extra** naming the reason — like
`mem_reasoning`. Never fork the shared tool under the same name.

---

## The interactive write gate (one core, thin adapters)

A commit hook sees a change only when it is committed. The interactive gate
refuses a native write at the tool call when no live governance lock covers the
repo. There is ONE decision, `ops/scripts/lib/write-gate.py`, and it holds no
table of its own: it asks `loop-gov-classify.py` what a shell command is and
`loop-gov.py check_repo_lock` whether the repo is covered.

Closing a cycle releases its lock, so the push that follows has none. The core
therefore allows one lock-free write besides the `begin_change` bootstrap: a
plain `git push` (no flags, no compound, optionally `<remote>` and the current
branch) when `review-receipt-check.py --scan` says a CLEAN review receipt
covers `origin/main..HEAD`. That is the rule the pre-push hook and the Hermes
enforcer already apply, called and not copied. It is asked only after
governance answered "no lock"; unreachable governance stays a refusal.

An adapter is a translator. It maps the host's pre-tool payload to the
normalized event, runs the core, and emits the host's native block:

```
{"harness": "...", "kind": "shell" | "write", "command": "...", "paths": ["..."], "cwd": "/abs"}
  -> {"decision": "allow" | "deny", "reason": "<code>", "repo": "...", "message": "..."}
```

Every non-zero exit, timeout or unreadable answer is a BLOCK. The core's worst
case is 20 s, so an adapter's own limit must exceed that and sit inside the
host's hook timeout: measured on Claude Code, a hook the HOST times out lets
the tool run. Where the host has a fail-closed setting (Codex `onFailure:
block`), the installer sets it. Where a host skips an adapter it cannot load
(OpenCode, Kilo) or has not been told to trust (Codex), the gate is declared
PARTIAL and the doctor reports it, never as a pass.

To add a host: probe its interception API by execution (rule 7) and commit the
transcript under `docs/evidence/`, write the translator, register it from the
host's installer with a `--remove` path, add `capabilities.governance-gate` to
the registry, and add the host to the doctor's write-gate check. A host that
cannot be probed stays in `governance_gate_gaps`; it is never assumed gateable.

What each gate covers, and what it does not, is stated per host in
`registry.yaml` (`capabilities.governance-gate` and `governance_gate_gaps`).
Limits common to all of them: a shell command is attributed to the repo
containing its cwd, so a shell write into a different repo is caught at commit
time only, and MCP tools never reach a pre-tool hook. Pi's extension also
recognises two exact literals itself, the explicit-repo `begin_change` and the
sanctioned `fleet-update.sh`, and only when the core or its classifier cannot
answer: without them a host with a broken core could not be repaired from Pi.

---

## Drift guards (tests, not intentions)

`tests/test_context_harnesses.py` enforces the invariant:

- every adapter references the contract and reaches the store via `dispatch()`;
- the plugin may not carry a hand-written schema list;
- the Pi extension may only register tool names the contract actually has;
- `mem_reasoning` is the *only* host-local exception, and it must state why.

A rule with no test is a preference. These are enforced.

---

## Checklist before shipping anything agent-facing

- [ ] Does it work from **at least two different harnesses**?
- [ ] Is the semantics in **one** place, with adapters that add none?
- [ ] Are schemas/metadata **derived**, not duplicated?
- [ ] Does an unreachable dependency **fail open with a visible message** (never
      a silent empty result, never a fallback implementation)?
- [ ] Does it work on **Linux and macOS**?
- [ ] Is there a **drift guard**, not just a doc?
- [ ] Would a *new* agent discover it? (registry + skill + generated README)
