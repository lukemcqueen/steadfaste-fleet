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

## P0 — verify which setting wins (DONE 2026-12-14)
Question: does `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` flatten every lane to Sonnet?

Evidence, on this host with the variable set to `sonnet` in both the process
environment and `~/.claude/settings.json`: a `jev-lane-small` subagent reported
`claude-haiku-5-5` and a `jev-lane-escalate` subagent reported `claude-opus-5-5`.
**The agent file's own `model:` wins; the lanes are not flattened.**

Limit: the model id is the subagent's own statement from its system prompt, not a
harness log. P1 therefore also records the model per delegated run from the
transcript (the assistant message's `model` field), which is the authoritative source,
and the doctor check below re-verifies it.

## P1 — measure (shadow mode; no model changes)
Per delegated task record: task, Jev lane picked, model actually run (from the
transcript), attempts, first-time check result, escalations, tokens and cost.
- A repo-owned recorder (`ops/scripts/manage/lane-outcomes.py`) reads Claude Code
  subagent transcripts and `jev lane step` results and appends one row per task to a
  local store; no network, no personal data, task text hashed not stored.
- Doctor check: lane agent files exist, each declared model equals the model the
  transcripts show it ran on (catches any future flattening), and the recorder's last
  row is fresh.
- Done when: about 2 weeks or ~100 tasks logged. Only 9 transcripts exist for this
  repo today, which is why a replay is not possible.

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
