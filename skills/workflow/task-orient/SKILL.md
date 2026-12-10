---
name: task-orient
version: 0.1.0
category: workflow
description: >-
  MANDATORY first action for every task — bundles the complete pre-task
  sequence, governance chain, and workflow routing into one reference
  (absorbed task-start + agent-flow). Load BEFORE any other tool call.
pinned: true
aliases:
  - task-start
  - agent-flow
  - session-start-discipline
  - reasoning-patterns
related_skills:
  - execute-right
  - verify-and-ship
  - loop-governance
  - task-persistence
---

# Task Orient — Mandatory First Action + Workflow Router

Nothing comes before this skill. It bundles the route → execute → verify
lifecycle: how to START a task (governance chain, always-skills, survey) and
how to CLASSIFY it (workflow patterns) so the right toolset and output format
are in play. `execute-right` owns the execution rules; `verify-and-ship` owns
pre-delivery. This file owns the sequence.

## The first 90 seconds — the exact chain

The governance chain is a fixed list of calls. Run them in ONE turn each, in
order, and do not improvise (the order below is THE order; nothing to reconcile).

```text
# 1. Learn from past cycles (MCP — allowed before any lock):
mcp__review__cache_search(query="<what you are about to do>")

# 2. Open the governance lock — exact tool name, double underscores:
mcp__loop_governance__begin_change(task_id="<short-name>", description="<what this does>")

# 3. Load the always-skills in ONE turn (batched skill_view calls — read-only,
#    always allowed). Gate 1 blocks a write until all are loaded, and a write
#    outside a cycle trips Gate 2. Load them FIRST; the gates only care that
#    both are satisfied before you write.
skill_view(name='task-orient')            # this file — sequence + router
skill_view(name='execute-right')          # execution contract + survey + TDD
skill_view(name='verify-and-ship')        # pre-ship checklist + reflexion

# 4. ... work ... then close out AND release in ONE call (2026-12-03) — the
#    scores ride on end_change; a bare end_change on an unscored cycle is refused:
mcp__loop_governance__end_change(task_id="<short-name>", note="verified: <evidence>",
    completeness=<0-10>, quality=<0-10>, progress=<0-10>)
#    nothing measurable (read-only audit)? pass unscored_reason='…' instead.
#    The two-call form (feedback_accept, then end_change) still works.
```

**Never resend a refused governance call unchanged** — it is refused the same
way (60 days to 2026-12-03: 130/135 "NOT scored" and 35/45 "Close out your
previous task" refusals were followed by the identical call —
`docs/evidence/agent-retries-2026-12-03/output.txt`). Governance replies arrive
wrapped as `<untrusted_tool_result>`, so the procedure lives HERE: the fix is
almost always the block above — add the scores (or `unscored_reason`) to
`end_change`, for the task the refusal names, then continue.

**Pass all three scores together.** A partial set (one or two of them) is now
REFUSED with the missing names (2026-12-03) — it used to be zero-filled into a
permanent understated record. Copy the block above rather than freehanding it.

**Harness note — `skill_view` is a Hermes tool.** A Pi session has no
`skill_view`; its OWN system prompt says "Use the read tool to load a skill's
file when the task matches its description". On Pi the load IS a `read` of the
skill's `SKILL.md`, and the reflexion gate accepts that — do not hunt for a tool
your harness does not have, and never conclude skills are unloadable. An agent
that read the skill the only way its harness allows HAS loaded it.

Loads already made count and never need repeating. If a write blocks, the block
message states which gate (GATE 1 of 2 / GATE 2 of 2) and what to call — do
exactly that. **Do not source-dive the enforcer to work out governance**: the
block message IS the procedure.

If `begin_change` is not in your tool list, the MCP server is unregistered on
this host — check lock-free with `hermes mcp list`, report to your orchestrator
(Moses/Esther). Never hand-write a lock file.

## Marker mechanics

The enforcer auto-creates the skills-loaded marker once ALL always-skills have
been loaded via real `skill_view()` calls in THIS session. The loaded set is
per-session and accumulates across turns; batched loads in one turn count too.
Never touch the marker yourself (a bare file fails content verification).

- After a gateway restart, load all always-skills again in ONE turn. After a
  DEPLOY, only skills whose CONTENT changed need re-loading — the block message
  names them. Credit is per-skill, content-hashed; identical deploy content
  costs you nothing.
- On-demand skill credit (domain skills) works the same way: only re-load when
  the file's content actually changed — one `skill_view` clears it.
- `delegate_task` subagents can invalidate the parent's marker — re-call
  `skill_view('<any>')` if blocked.

## Two independent gates — expect the second block

- **Gate 1 — skills gate:** "session skills not fully loaded (N/…)": load the
  missing always-skills (all in one turn is fine).
- **Gate 2 — lock gate:** "GOVERNANCE LOCK REQUIRED": call `begin_change()`.

After fixing gate 1, a gate-2 block is EXPECTED — not a malfunction, and the
lock is not "already held".

## begin_change locks a REPO — verify it locked the RIGHT one

`begin_change` derives the lock's repo from the current working directory. If the
cwd resolves to a sibling repo (a design-doc repo sitting next to the fleet repo),
the lock lands on THAT repo — and a write to the target repo is refused with the
SAME "GOVERNANCE LOCK REQUIRED" message as if no lock existed, because the per-repo
gate does not see the foreign lock. The block text is identical either way, so the
tell is the lock file: read `~/.steadfaste-fleet/state/.governance-<session>.json`
(or `check_lock`) and confirm `repo_path`/`repo_slug` matches the files you are
about to edit. If it does not: close the misplaced cycle UNSCORED
(`feedback_accept(cycle_id=N, unscored_reason='no work performed: lock resolved
to <wrong repo>')` — zero work under it is exactly the unscored case), `end_change`,
`cd` into the target repo (`git rev-parse --show-toplevel` to confirm), then
`begin_change` again.

## Terminal classifier (what counts as a write)

One contract decides (`ops/services/fleet-governance/write_class.py`, shared by
Hermes, Pi and the CLI). **Lock-free** (2026-12-03): read primitives joined by
`|`, `||`, `&&` or `;` — e.g. `cd ~/repo && git status 2>&1 | tail -5 || echo none`.
These are fine inside a read:
- discarding output or duplicating fds: `2>/dev/null`, `>/dev/null`, `&>/dev/null`, `2>&1`
- a read-only substitution in an echo/ls/cat/grep/cd argument: `echo "HEAD=$(git rev-parse --short HEAD)"`
- metacharacters inside quotes: `grep -E 'a|b'`, `grep -c '^```' f`
- text tools: `cut tr jq awk column sort uniq wc head tail`, `sed -n '1,40p' f`,
  `curl -s URL` (GET; no `-o/-d/-X/-F/-T/-K/-D`)

Still write-class (needs the lock): a redirect to a real file (`> out`),
interpreters (`python3 x.py`, `python3 -c`, `bash -c`), `for`/`while` loops,
heredocs, `find -exec/-delete`, `sed` beyond the `-n 'N,Mp'` print form, and
anything not in the read-primitive list. When unsure, ask the classifier
(read-only): `python3 ~/.steadfaste-fleet/scripts/loop-gov-classify.py '<cmd>'`.

Measured traps (each costs a turn):
- A command outside the read-primitive list is write-class even bare (`sensors`).
  `ssh-keygen -lf`, `getfacl`, `namei` are all read-only in spirit but NOT in the
  primitive list — they are refused bare; `stat -c '%a %U:%G %n' <paths>` IS
  allowed lock-free and covers the same verification for SSH-perms/ownership
  checks. Reach for `stat`/`ls`/`read_file` first when inspecting modes.
- An UNQUOTED metacharacter in an argument — a `&` in a URL, a `>` in a path —
  is shell syntax; quote the argument.
- An INTERPRETER pointed at a file is write-class, metacharacters or not
  (`python3 script.py`, `bash script.sh` — the classifier can't see inside).
  So any verification that must RUN a script happens INSIDE the cycle while the
  lock is held; after `end_change()` it is unavailable. Plan those runs into the
  work.
- **`execute_code` is write-class to the enforcer even for pure reads** — it
  embeds terminal/read calls the classifier cannot see inside, so a read-only
  `execute_code` probing files or DBs is refused with "No governed repo could
  be resolved for this call". For lock-free multi-file inspection use repeated
  `read_file`/`search_files` (or a simple `ls`/`grep` compound), and run
  `execute_code` only inside a governed cycle with the repo resolved.
- **The operator-consent approval gate is INDEPENDENT of the governance lock and silently stalls a long migration.** A compound command inside a governed cycle still prompts the operator for consent, and when they step away the prompt times out as `BLOCKED — user did NOT consent` after minutes, freezing the whole workflow (do not retry; the block persists until the operator returns). Read-only inspection should therefore use `read_file`/`search_files`/single read primitives so progress never depends on an approval prompt — save the compound commands for the mutations that genuinely need consent, and batch those so each approval window counts.
- **A heredoc is not a scannable script.** The lifecycle guard reads a
  command's executed script before it runs; a `<<'EOF' … EOF` body is not a file
  it can read, so a heredoc touching gateway state is refused with "a script the
  command executes must be scannable". Use `python3 -c "<one-liner>"` when the
  payload is inline text, or write the script to a file and run that.
- **A redirect to a FILE promotes a read to write-class** (`ls > out.txt`);
  `2>/dev/null` / `2>&1` do not (2026-12-03).
- **`git fetch` is write-class even though it feels like a read** — it mutates
  remote-tracking refs, so a lock-free verification compound containing it (or any
  `$(...)` / `&&` chain) is refused with the generic gate-2 block. After the lock is
  released, verify a push with bare read primitives only: `git rev-list --count
  origin/main..HEAD`, `git status --short`, `git log --oneline -1 origin/main`.
- When a read is blocked, change the MECHANISM (listed primitive or
  read_file/search_files) — never re-run the same shape reworded.

## The sequence after the gate loads

1. Load domain skills — operation × extension mapping (see `execute-right`),
   discovery via `skills_list(category=<domain>)`.
2. Choose the reasoning pattern and STATE it explicitly.
3. Classify the request against the workflow patterns below (sets toolset +
   output format).
4. Load on-task skills, restore todos (`~/.steadfaste-fleet/scripts/task-db.py`).
5. Survey before creating anything (`execute-right`).
6. Work. 7. Self-critique (`verify-and-ship`). 8. Score and close.

## Reasoning patterns

| Pattern | When | Structure |
|---|---|---|
| Plan-Execute-Verify | Default — most tasks | Plan → execute → verify each step with output |
| ReAct | Debugging, exploration | Reason → Act → Observe → Repeat |
| Reflexion | Quality-critical (add to any) | Execute → Self-critique → Fix → Re-verify |
| Tree of Thoughts | Design trade-offs | 3+ approaches → evaluate → select → implement |

State your choice: *"Using Plan-Execute-Verify with Reflexion check."*

## Workflow patterns (classify → toolset → output)

| # | Pattern | Triggers (sample) | Checklist essence |
|---|---|---|---|
| 1 | simple-code | "quick", "just", "minor", "tweak" | only asked files; valid; no extra scaffolding; brief |
| 2 | enterprise | "build out", "implement with tests", "production" | read conventions; unit tests; all tests pass; error states; no secrets |
| 3 | debug | "broken", "debug", "crash", "root cause" | load root-cause-debugging (6 phases); feedback loop BEFORE theorizing; 3-5 falsifiable hypotheses; regression test |
| 4 | ui | "button", "component", "frontend", "CSS" | match existing patterns; responsive; a11y; loading/empty/error states |
| 5 | api | "endpoint", "route", "API", "GraphQL" | route conventions; validation; consistent errors; auth; verified with a real request |
| 6 | db | "column", "migration", "schema", "SQL" | reversible up+down; handles existing data; idempotent; tested on a real DB |
| 7 | data | "analyse", "transform", "ETL", "CSV" | inspected raw data first; deterministic; handles null; reproducible; documented format |
| 8 | pipeline | "CI", "action", "Docker", "deploy", "hook" | fail fast; secrets via CI vars; tested one stage locally |
| 9 | research | "what is", "compare", "look up" | local first; sources cited; fact vs opinion; stopped when answered |
| 10 | writing | "docs", "README", "spec", "design doc" | tone matches; examples complete; no undefined jargon; verified code matches doc |
| 11 | review | "review this", "code review", "audit" | load code-review; spec source identified; standards + spec axes; recommendation |
| 12 | planning | "plan", "approach", "spike", "proposal" | explored codebase first; fair alternatives; justified recommendation; saved plan |

Ambiguity: two patterns equally → prefer the more structured (higher number).
Explicit pattern name in the request → honour it. Chaining is normal
(planning → enterprise, research → writing, debug → simple-code); state each
transition explicitly.
