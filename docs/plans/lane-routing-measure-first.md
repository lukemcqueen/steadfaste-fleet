# Plan — Jev lane routing for Claude Code: measure before switching

Source: research by the esther agent (operator-forwarded, 2026-12-14). Extends
[model-selection.md](model-selection.md) item 3 (Claude Code lanes). Nothing here
changes a model until P3, and P3 only for the measured winner.

## What is and is not claimed
- The two anecdotes in the original request (a Bremen 0.2 s screen-edit result, a
  Düsseldorf 50% -> 91% result) have **no source found**. They are not used here.
- The one published benchmark is a vendor's (TrueFoundry, ~1,280 prompts): routing
  across Haiku/Sonnet/Opus matched Opus overall (97.3% = 97.3%) at 57% lower cost,
  but hard tasks fell to 35% vs Opus 57%, medium 84% vs 88%. So routing is safe for
  easy and medium work and loses on hard work unless escalation catches it.
- Price (Anthropic list, per million in/out): Opus 5.5 $4/$20, Sonnet 5.5 $2/$10,
  Haiku 5.5 $0.10/$0.50. Opus -> Sonnet saves at most 50% of that work; Haiku for
  mechanical work is 40x cheaper than Opus. Prompt caches are per model, so
  switching models inside one session gives up cache savings.
- Expectation (an estimate, not a result): 25-40% saving at most on delegated coding
  work, mostly from Haiku on mechanical tasks. P2 is what proves or disproves it.

## What exists
- Fleet Claude Code hosts default to `opusplan` with `CLAUDE_CODE_SUBAGENT_MODEL=sonnet`
  (`ops/scripts/install/install-claude-usage-defaults.sh`; the doctor checks it).
- `~/.claude/agents/jev-lane-{small,medium,high,escalate}.md` (haiku/low, sonnet/medium,
  opus/medium, opus/high), owned by the hermes-jev-skills installer; `jev lane
  classify|step` work.
- The Hermes turn router (separate; OpenRouter pools) is out of scope.

## P0 — verify which setting wins (DONE; recorded in cycle 14248 and the P1 data below)
Question: does `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` flatten every lane to Sonnet?

Evidence, on this host with the variable set to `sonnet` in both the process
environment and `~/.claude/settings.json`: a `jev-lane-small` subagent reported
`claude-haiku-5-5` and a `jev-lane-escalate` subagent reported `claude-opus-5-5`.
**The agent file's own `model:` wins; the lanes are not flattened.**

Limit: those two ids were the subagents' own statements. The authoritative source is
Claude Code's per-run `agent-<id>.meta.json` (`model`) and the transcript's assistant
`message.model`; P1 reads those, and across 751 recorded lane runs on this host
(`python3 ops/scripts/manage/lane-outcomes.py --summary`, re-runnable) none that
Claude Code marks as caller-unnamed ran off its declared model.

## P1 — measure (no model changes; IMPLEMENTED)
Finding that changed the plan: the research counted 9 transcripts, but this host holds
751 lane subagent runs (`lane-outcomes.py --summary`: small 182, medium 368, high 192,
escalate 9). Jev's own `jev lane shadow` is the Hermes kanban policy and is `off` here,
so it does not observe Claude Code subagents; a repo-owned recorder was needed.
Per delegated task record: task, Jev lane picked, model actually run (from the
transcript), attempts, first-time check result, escalations, tokens and cost.
- `ops/scripts/manage/lane-outcomes.py` (logic in `fleet_doctor/lane_outcomes.py`,
  tests `tests/test_lane_outcomes.py`) appends one row per lane run to
  `~/.steadfaste-fleet/state/lane-outcomes.jsonl`: lane, declared model, models run,
  tokens, span, hashed task. No network; task text is never stored. Idempotent and
  flock-guarded, so concurrent runs never duplicate a row.
- Doctor check "Jev lane models" (enforced on every doctor run): each lane run Claude
  Code marks as caller-unnamed must have run on its agent file's model family; WARN
  names the lane. Runs where a caller chose the model are counted, not judged.
- NOT measured by P1 (limit): whether the work passed its checks, retries, escalations;
  a transcript does not say. `jev lane replay-build --claude-projects` derives that, and
  P2 consumes it; until then "cost per completed task" is not computable.
- Done when the store holds ~100 tasks with outcomes (the 751 runs give the cost side now).

## P2 — compare on cost per *completed* task
Same task set, two arms: (A) Opus at low/medium effort (Anthropic's own advice is to
test this simpler option first) vs (B) Sonnet + Haiku lanes with Jev escalation on
failed checks. Cost counts retries and escalations. Output: a report with both
numbers and the hard-task pass rate for each arm.

## P3 — switch only the winner
Enable lanes for the measured winner. Hard and security-sensitive tasks stay on Opus
(already the rule in `~/.claude/CLAUDE.md`). One setting rolls it back; the doctor
checks the setting. No bypass of any gate is involved at any phase.

## Known limits
- Sample size: ~100 tasks gives wide error bars on hard-task rates.
- Cost per task depends on prompt-cache hit rate, which differs between arms.
- Vendor benchmark is not independent; P2 on our own tasks is the deciding evidence.
