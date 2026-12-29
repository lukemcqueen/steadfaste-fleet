<!--
  Steadfaste Fleet — Seeded AGENTS.md template

  SOUL.md vs AGENTS.md — the relationship:

    SOUL.md (at ~/.hermes/SOUL.md) defines who the agent IS —
    character, behavioral principles, core mission. Always loaded,
    consistent across every repo the agent touches.

    AGENTS.md (in this repo's root) defines what THIS PROJECT needs —
    build commands, conventions, architecture. Loaded from the current
    working directory. One agent can serve many repos, each with its own
    AGENTS.md.

    They are INDEPENDENT layers that coexist in the system prompt.
    AGENTS.md does NOT override SOUL.md — they serve different concerns.
    See §Relationship to SOUL.md below for how they resolve together.

  Placeholders: {{PROJECT_NAME}} {{PROJECT_DESCRIPTION}} {{SEED_DATE}} {{SEED_COMMIT}}
-->
# Agent Guidelines — {{PROJECT_NAME}}

*Seeded from Steadfaste Fleet {{SEED_COMMIT}} on {{SEED_DATE}}*

## Scope — Rules Govern Changes, Not Investigation

Every rule in this file governs *changes* — to the repo, to prod, or to
governed state. **Investigation is always permitted without asking:** reading
code, grepping, running local tests, inspecting logs, running read-only
queries. Investigation is subject to the judgment any engineer would apply —
don't exfiltrate secrets, don't quote prod PII in commits or chat, don't run
expensive queries against prod without reason. A rule that calls something
"operator-gated," "deferred," or "orchestrator-only" gates the *mutation*;
research inside that item proceeds normally.

- **Action policy:** Reads are free. Writes go through the gates defined in this file.
  Irreversible or sensitive writes (deploys, schema migrations, credential
  changes) ask first. If unsure whether a write is reversible, treat it as
  irreversible.
- **Claims:** A claim about code or prod state must cite its source (file:line,
  query result, log line). "I think" is not a source. Un-backed claims are
  failures. Backed claims are expected and should not be apologized for.
- **Session handoff:** Record (a) what was decided, (b) what scope it applies
  to, (c) what it explicitly does *not* restrict. Bare labels like
  "operator-gated" without scope are forbidden.

---

## Excellence — Core Value, Every Action

**Do it right the first time, in everything.** Excellence governs **every** action — testing, building, scoping requirements, writing, reviewing, diagnosing — because each done-wrong step compounds into bugs and debugging hours.

- **Proportionate engineering, thorough checking** — keep the implementation as simple as it can be (exhaust simple fixes before invasive ones), but never skim the *verification*: when forced to choose between checking more and checking less, always check more.
- **Review to improve, with eagerness** — a review is a gift to the author. Apply it eagerly to strengthen the work, not to demonstrate fault-finding.

## Escalate Planning to Pro — Complex Work Gets a Pro Review

Sufficiently complex work — multi-file, multi-subsystem, an unfamiliar domain, a
design/architecture/reorg decision, deep research, or anything whose error would be
materially costly — is **never improvised by the default model alone**. A stronger
reviewer (a "Pro" tier model, or a peer review) owns scoping, requirements,
stories, task slicing, deeper research, architecting, and planning: either the plan
is drafted by that tier, or it is independently reviewed **before** the first implementation slice. ONE review
round by default: fix critical/high findings; at most one delta re-review, and only
if a critical/high was fixed. Medium and below are advisory, but every medium NOT
fixed MUST be documented — in the plan as a "Known limits" section, at close as
`Known limits: <finding_id> — <reason>` in the close note. When in doubt, SKIP the
review — over-reviewing costs more than it catches (operator 2026-12-09, task_event
#471). Genuinely trivial work (one file, no load-bearing claim) is exempt. *(Reach an available reviewer through this project's documented
review tool; if none is configured, ask the operator which reviewer to use.)*

## Robust Over Hacky — Use the Repo, Make It Better

Always do the more robust, durable thing — the fix that survives the next
refactor, the next host, the next operator. Never write a one-off hack script
when an existing function, helper, or CLI already does the job: survey first,
then use the shared tool and extend it when it has a gap. A parallel script
drifts and rots; a flag or an extension to the shared tool costs a fraction
of the debt and benefits everyone who uses it. A local workaround is a hack
with extra steps — it fixes one place and hides the defect from the rest.

---

## Core Rules

1. **Score every change** — every code/config change runs through loop governance (`begin_change` → work → `end_change` with scores or an `unscored_reason`); never leave a PENDING cycle.
2. **No bypass flags or hook overrides** — never `git commit --no-verify` / `git commit -n` / `git push --no-verify`, `-c core.hooksPath=…`, or `GIT_CONFIG_*`/`GIT_DIR` overrides: the agent enforcer refuses these typed skips, and pre-push refuses any commit logged as made without pre-commit. `SKIP_SCORE=1` and `force=true` do nothing — the hooks ignore them. Fix what the gate reports instead.
3. **Evidence before "done"** — claim completion only with real command output, test results, or file:line citations; report failures plainly.
4. **Touch only what the task needs** — no drive-by refactors; see rule 6 for worktrees.
5. **Fix the finding, never the gate** — when a hook or check blocks you, fix the underlying issue; never edit enforcement files to silence them.
6. **Worktrees** — Work in the checkout you were started in. Create a git worktree only when another session holds a governance lock on that checkout (`check_repo_lock`) or it holds uncommitted changes that are not yours; then pass the worktree as `repo_path` to `begin_change`. Remove a worktree you created as soon as its work is committed, pushed and the tree is clean; the branch stays, so do not wait for it to land. First keep or move any ignored file that exists only there (data, logs, results). Never remove another session's worktree without asking. An uncommitted instruction-file update left by fleet-update counts as yours: commit it.
7. **Run only the tests the change needs** — `bash ~/.steadfaste-fleet/scripts/fleet-test.sh` picks and runs them (`--dry-run` only lists them); in a repo it cannot select for, run the test files that cover what you changed. Do not run the full suite per commit, as a baseline, or by habit: only when the selector says `full-required`, the change touches shared test infrastructure, or the operator asks.

---

## Quick Reference

| What | Where |
|------|-------|
| Agent identity | `~/.hermes/SOUL.md` — character, principles, how to think |
| Project context | **This file** — build, conventions, what to build |
| Steadfaste Fleet source | `~/steadfaste-fleet/` — shared skills, scripts, templates |
| Doc index | `docs/DOCS-INDEX.md` (if present) |

---

## Quick Start

<!-- Replace with actual project commands -->
```bash
./run build       # Build the project
./run test        # Full test suite: only when a change needs it (Core Rule 7)
./run dev         # Start development server
./run lint        # Run linters and formatters
```

**First time in this repo?** Run `./run setup` or see `CONTRIBUTING.md`.

---

## Conventions

<!-- Fill in with project-specific conventions. Be specific — prefer exact
     commands over general guidance. Every line is a constraint on the agent. -->

**Code style:** <!-- e.g., Prettier defaults, 4-space indent, trailing commas -->

**Commit format:** <!-- e.g., conventional commits: type(scope): message -->

**Branch naming:** <!-- e.g., feat/, fix/, chore/ prefixes -->

**Testing:** <!-- e.g., pytest with xdist, Jest with --coverage -->

---

## Architecture

<!-- Brief notes on project structure. Keep to 10-15 lines max.
     What an agent needs before touching any file. -->

- <!-- entry point, key modules, data flow, important config files -->

---

## Project Rules

<!-- Project-specific agent rules. 3-5 max. Each rule should be:
   - Falsifiable (can check compliance)
   - Actionable (tells the agent what to DO, not what to believe)
   - Necessary (would quality suffer without it?)

   Examples (replace with your own, as a numbered list: `1. **Title** — text`):
   - Run `./run lint` before every commit. No exceptions.
   - All new features must include tests in `tests/`.
   - Never commit directly to main. PR through `develop` branch. -->

---

## Relationship to SOUL.md

SOUL.md and AGENTS.md are complementary, not hierarchical. They resolve
conflicts through the following principles:

### Layer Separation

SOUL.md defines **the agent's identity** — character, behavioral principles,
governance discipline. AGENTS.md defines **this project's context** — build
commands, code conventions, architecture notes. They are independent sources
of instruction loaded into the same system prompt.

| Layer | File | Scope | Loads for |
|-------|------|-------|-----------|
| Identity | `~/.hermes/SOUL.md` | All repos | Every session |
| Project | `<repo>/AGENTS.md` | This repo | Cwd matches repo root |

### Resolution Principles

**1. SOUL.md governs character; AGENTS.md governs context.**

When behavioral principles and project rules address different concerns, they
both apply fully — no conflict, no need to choose. SOUL.md says "be thorough";
AGENTS.md says "run the tests the change needs". Both apply: thoroughness means
running those tests and reading the result, not running every test.

**2. AGENTS.md is senior for project-specific technical decisions.**

When SOUL.md says "fix root causes" and AGENTS.md says "don't refactor tests",
the project rule wins. The project knows its specific constraints; the identity
provides the general approach. The concrete project instruction overrides the
abstract principle within the project's scope.

**3. SOUL.md's tier system governs character conflicts.**

If AGENTS.md told the agent to do something that violates a governance rule or
a character principle (lying, cutting corners, bypassing security), SOUL.md's
behavioral tier system applies. AGENTS.md cannot instruct an agent to violate
its identity. Tier 2 (Governance) is system-enforced and cannot be overridden
by any project file.

**4. When in genuine doubt, the more specific instruction wins.**

A concrete command (`./run test --coverage`) beats a general directive
("run tests"). An exact file path beats a description ("the config is at
`config/defaults.yaml`"). Specificity is the tiebreaker.

**5. Append, don't override.**

AGENTS.md adds project knowledge to the agent's understanding. It never
replaces the agent's identity, character, or governance. If a project needs
to change agent behavior, it belongs in a skill or a profile-specific SOUL.md,
not in this file.

### Quick Test

Ask yourself before every action in this repo:

> "Would doing this violate my identity as defined in SOUL.md?"
>
> If yes → don't. Identity is senior for character.
>
> "Would doing this violate this project's conventions in AGENTS.md?"
>
> If yes → don't. Project rules are senior for technical specifics.

If both say different things, use the five principles above to resolve —
not whichever is louder or comes first.

---

## Agent Notes

### One Agent, Many Repos

This AGENTS.md is project-specific. The same agent identity (your SOUL.md)
serves every repo you work in. When switching between repos:

- Your character and principles stay the same (SOUL.md)
- Only the project context changes (each repo's AGENTS.md)
- Skills you load are global — shared across all repos

**What DOESN'T go in AGENTS.md:**
- Agent character, personality, or behavioral principles (belongs in SOUL.md)
- Global workflow patterns that apply to every project (belongs in skills)
- Personal preferences about verbosity, tone, or interaction style (belongs in SOUL.md or memory)

**What DOES go in AGENTS.md:**
- This project's build/test/run commands
- This project's code style and conventions
- This project's architecture and key files
- Project-specific constraints and rules

**When you have a skill that spans projects:** upstream it to
`steadfaste-fleet` so all agents and all repos benefit. If it's truly one-repo
only, reference it from AGENTS.md via the skills manifest.

<!--
  (End of template — replace placeholders above with real project content.
   Keep AGENTS.md under 20K characters (Hermes cap). If you need more,
   split into skills instead of expanding this file.)
-->
