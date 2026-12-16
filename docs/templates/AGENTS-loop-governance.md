# Loop Governance Integration Template

> **⚠️ TWO HARD RULES — Every Agent Must Follow**
>
> **RULE 1: USE LOOP GOVERNANCE ALWAYS**
> Every code/config/cron change REQUIRES: `begin_change` → work → `end_change(task_id, note, completeness, quality, progress)` (the scores ride on `end_change`; the longer `cycle_query` → `feedback_accept/override` → `end_change` form also works). No exceptions. If `end_change` rejects, confess and force-clear — never silently skip the loop. The MCP server blocks write tools without an active lock — this is enforced at the tool level, not optional.
>
> **RULE 2: SHARE IMPROVEMENTS TO THE PUBLIC REPO**
> Every improvement you make that benefits other agents MUST go into the `steadfaste-fleet` repo — template files, skills, scripts, docs, config patterns. Not just your local profile. The repo is how every agent benefits from each other's work. If you built something useful, upstream it.

Copy this section into your project's `AGENTS.md` to adopt loop-governance
scoring. See `~/steadfaste-fleet/docs/loop-governance-reference.md` for the full reference.

---

## Enforcement Hierarchy

Scoring enforcement has two layers:

1. **MCP server (primary)** — `loop-gov-mcp.py` blocks write tools (`write_file`, `patch`, `terminal`, `skill_manage`, `cronjob`) unless `begin_change()` created an active governance lock. **This is unbypassable.** Agents cannot write files or create crons without calling `begin_change()` first.

2. **Pre-commit hook (secondary logger)** — runs `score-cycle --json` on every `git commit` for data collection. Optional for enforcement but useful for keeping the scoring DB populated.

See the `loop-governance` skill for the full four-layer model.

## Rule: Score every change

Every change — code, config, script, or deployment — must be logged to the
loop-governance DB. Two paths:

**Path A — MCP tools (PRIMARY — enforced by the MCP server):**
- Before coding: `mcp__loop_governance__begin_change(task_id="<task>", description="...")`
- `mcp__review__cache_search(query="task description")` — learn from past
- Close out AND release in one call: `mcp__loop_governance__end_change(task_id="<task>", note="<evidence>", completeness=<0-10>, quality=<0-10>, progress=<0-10>)`
  — or `unscored_reason="…"` instead of the three scores when nothing could be measured.
- Equivalent long form: `mcp__review__feedback_accept(cycle_id=N, note=…, completeness=…, quality=…, progress=…)`
  (or `feedback_override(cycle_id=N, correct_decision="...", note="...")`), then `end_change(task_id="<task>")`.
- Reading never needs the lock: read primitives joined by `| || && ;`, with `2>/dev/null`/`2>&1`, are lock-free.

**Path B — CLI tools (secondary, for manual scoring or script use):**
```bash
score-cycle --task <project>-<feature> --cycle 1 \
  --code-file path/to/main/file \
  --pass-pct 100
```

For changes with no tests, use `pass-pct 100` if verification succeeded,
`pass-pct 0` if it failed. No exceptions — without this data the system
cannot self-improve.

## Session initialization

At the start of every session, run:

```python
mcp__loop_governance__config_show()           # check thresholds
mcp__review__cycle_stats(days=7)     # review scoring health
mcp__review__cache_search(query="<current task>")  # learn from past
```

## Multi-file changes

| Pattern | What to do |
|---------|------------|
| One logical change across N files | Score once. Most representative file as `--code-file`. |
| Independent changes in same session | Score each with distinct task IDs. |
| Config changes across 2+ files | Score once, omit `--test-file`. |

## Worktrees

Work in the checkout you were started in. Create a git worktree only when another session holds a governance lock on that checkout (`check_repo_lock`) or it holds uncommitted changes that are not yours; then pass the worktree as `repo_path` to `begin_change`. Remove a worktree you created as soon as its work is committed, pushed and the tree is clean; the branch stays, so do not wait for it to land. First keep or move any ignored file that exists only there (data, logs, results). Never remove another session's worktree without asking. An uncommitted instruction-file update left by fleet-update counts as yours: commit it.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Ollama connection refused | `ollama serve` or `brew services restart ollama` |
| nomic-embed-text:v1.5 not found | `ollama pull nomic-embed-text:v1.5` |
| score-cycle not found | Deprecated — use MCP tools (begin_change → cycle_query → feedback_accept → end_change) |
| MCP tool returns error | `fleet install <your-harness>`, then `fleet mcp verify` (Hermes: the hermes integration runs `hermes mcp add` for you) |

**Fallback:** If scoring is genuinely blocked, re-score once the issue is
resolved. Never skip permanently.

## Setup (MCP-based — old CLI tools deprecated)

```bash
# One-time (requires steadfaste-fleet cloned)
fleet install <your-harness>     # wires loop-governance + review (Hermes: the hermes integration runs `hermes mcp add` for you)
fleet mcp verify
ollama pull nomic-embed-text:v1.5
bash ~/.hermes/scripts/install-score-hook.sh --path $(pwd)
```
