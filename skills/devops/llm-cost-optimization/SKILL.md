---
name: llm-cost-optimization
description: "Cut LLM API spend: cache-hit rate, thinking mode, telemetry."
version: 1.1.0
category: devops
platforms: [linux, macos]
aliases:
  - llm-cost-engineering
metadata:
  hermes:
    tags: [cost, cache, tokens, llm, deepseek, observability, spending]
    related_skills: [cron-cost-scheduling]
---

# LLM Cost Optimization

Class-level playbook for reducing LLM API spend on a fleet of agents. Built from
the 2026-08-21 HC gaps party (Luke's fleet: $8/day pre-hike → $15–20/day after
DeepSeek's Aug-16-2026 price increase; target <$10/day).
Consolidated 2026-08-22: absorbed llm-cost-engineering (pricing mechanics,
audit reading, installer pitfalls, verification).

## The core insight: cache-hit rate IS the cost

For DeepSeek v4-flash (and most providers with automatic prefix caching), the
price spread between cache-hit and cache-miss input tokens is **~31×**
($0.007/M hit vs $0.22/M miss off-peak). Output tokens are a distant second
driver. Every cost conversation starts with: **what is the cache-hit rate, and
is the prefix stable?**

> ⚠️ **MEASURED 2026-12-02 (live OpenRouter rates) — the 31× spread is HISTORY.**
> Today's cache-read discounts are **23–50%** off input, not 90%+: `deepseek-v4-flash-0731`
> $0.048/M in vs $0.035/M cache-read; `qwen3-coder-30b-a3b-instruct` $0.07/M in with
> cache-read billed at ~50% (no `input_cache_read` field on the live API → billed near
> input price). DeepSeek's Aug-2026 pricing (which produced the 31× table below) no longer
> applies. **Consequence: re-sent context is now only 23–50% cheaper than fresh input, so the
> dominant lever is TOTAL context re-sent (session length, compaction, byte-stable system
> prompts), not the hit/miss ratio.** Recompute the table from live prices before claiming
> cache discipline is the #1 lever. The one remaining 31×-class gap is OUTPUT-heavy
> reasoning on `deepseek-v4-pro-0813` ($4.30/M out) vs the undated `deepseek-v4-pro` alias
> ($1.51/M out) — but the undated alias's INPUT is 8× pricier ($0.888 vs $0.111/M), which
> dominates for input-heavy surfaces like close-gate reviews. Always price the ACTUAL surface's
> input/output mix, never the blended headline.

| Scenario (50M prompt tokens/day) | $/day |
|----------------------------------|-------|
| 95% cache hit | ~$1.2 |
| 80% cache hit | ~$4.5 |
| 70% cache hit | ~$8.5 |
| 50% cache hit | ~$13.6 |

## Cache mechanics (provider-agnostic rules)

1. **Prefix-based, automatic.** A request hits cache only if its prefix fully
   matches a persisted prefix unit. No config to enable; the API reports the
   split (`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`).
2. **TTL is hours-to-days** after last use. Weekly jobs often go cold between
   runs; daily/hourly jobs stay warm.
3. **Cache construction takes seconds** — the first request after any change is
   a miss, then identical prefixes hit. Model migration = cold cache for ~1 run.
4. **The prefix is the system prompt + prior conversation.** ANY byte change in
   the system prompt (memory write, skill load, dynamic content, timestamp)
   busts the entire prefix — all history re-bills at miss price.
5. **`prompt_tokens` in audit logs is cumulative across turns**, not per-call.
   A 26M-token "run" is a long session (100+ turns re-sending growing context),
   not a single giant call — 1M context limits make single calls impossible.

## The five levers (ranked)

1. **Byte-stable system prompt** (biggest lever). Write memory at session end,
   never mid-session; keep skills-index ordering stable; no timestamps/random
   content in the system prompt; move dynamic content to the END of the prompt
   so the stable prefix keeps caching.
2. **One long session per domain, not many short ones.** Turn N+1 reuses
   turns 1..N as its prefix → ~100% hit after the first turn (see
   session-continuation economics below). Splitting work across tiny sessions
   resets the prefix every time and pays the 67K system-prompt cold start again.
3. **Keep cron prompts + skill lists stable.** Don't edit hot jobs casually;
   hourly jobs stay warm all day only if prompt and skill set don't churn.
4. **Measure the split per run.** `usage_audit.jsonl` should carry
   `cache_read_tokens`/`cache_write_tokens`; without the split every cost claim
   is a guess. Verify capture is actually LOADED (gateway restart), not just
   patched on disk — see the deployed≠loaded pitfall.
5. **Off-peak scheduling** (2× peak pricing on DeepSeek: 01:00–04:00 &
   06:00–10:00 UTC). Real but small — ~$1/day ceiling on a fleet; never move
   daytime-service or overnight-orchestrator crons; cadence consistency beats
   the specific hour (moving a cron can bust its prefix cache).

## Thinking mode bills as OUTPUT

Thinking/reasoning tokens are output-priced and NEVER cached. On a thinking
model, reasoning can be 6× the answer text (55K thinking vs 9K answer in a
normal session). **Disable thinking on mechanical jobs** (`reasoning_effort:
none` on dreams, briefings, prunes, eval) — verified −54% output tokens on the
same job. Keep it on reasoning-heavy work (orchestrator decisions, diagnosis,
evaluation). Pin via the cron manifest so it survives deploys, not just live
jobs.json (live edits get reverted by fleet-update).

**"Start with a pro model and sub-agent to cheaper models" is usually the WRONG cost move for a single whole-document pass.** Fan-out re-sends the full material to every worker (input cost × N) AND the pro re-reads it to synthesize — more total tokens than one bounded call. Fan-out only wins when each sub-task needs a *slice* of the input (decomposable subtasks, not a holistic review). For an adversarial review of one plan/diff (whole-document judgement), bound the single call instead: explicit `reasoning_effort` + a `max_tokens` high enough to still judge. Quote the ratio when recommending a model*: the output-heavy surfaces are dominated by OUTPUT price, not input — pick by completion $/M, and remember an alias (unpinned id) resolves to a pricier revision silently.

**An effort probe that a model ACCEPTS a level is evidence of reachability, NOT of quality parity.** "low accepted" means the API didn't 400; it does not mean low performs like high, and the operator is the authority on which levels a model genuinely has (a config may list a level the physical model does not really do, e.g. a flash model with no meaningful medium — do not argue with the operator's field knowledge using a config comment). When asked "would low work just as well," the honest answer without a quality head-to-head is: *low is cheaper but unproven equal; run the measured head-to-head (recall AND precision) before promoting it.* — a level a model does not accept either 400s the request or is
silently ignored, and the whole point is the token bill. Probe each pool model at
each level WITH a no-effort baseline, separate the two non-acceptance shapes
(level REFUSED while the bare request works = a model you declare without that
value; bare request fails too = a route/data-policy problem, exclude the model
with the reason and declare nothing), declare only verified levels, and key the
going map on EXACT `provider:model`. Full protocol + the gate-model-replacement
head-to-head in `references/model-selection-for-cost.md`.

## Session-continuation economics (same session vs new)

Same-session continuation is CHEAPER and better, because re-sent history is a
cache hit (~31× cheaper than fresh content):

| Pattern | Cost (modeled) |
|---------|----------------|
| 1×150 turns (same session) | $0.79 |
| 3×50 turns (3 sessions) | $0.48 |
| 5×30 turns (5 sessions) | $0.45 |

The long session costs only ~$0.30 more and that gap is history re-sends at hit
price — the cheapest thing you can buy. The real enemies:

1. **Cache busts** (memory write mid-session, skill load, dynamic system
   prompt): one bust every 10 turns turns $0.79 into $2.39 (3×).
2. **The system prompt is a per-session tax** (67K on this fleet): fewer
   sessions = fewer cold starts. Shrinking it (skills index, tool schemas)
   lowers the tax on every session.
3. **Thinking tokens are the same either way** — session structure doesn't
   affect them; only `reasoning_effort: none` does.

Rule: keep one session while the topic is coherent AND the prefix stays stable.
Start fresh only on a context switch or when the session is so large that
compaction/rewrites fire (those bust cache worse than a fresh start).

## Reading usage_audit.jsonl (what the numbers actually mean)

- `prompt_tokens` per run is CUMULATIVE across turns — a 26M-token "prompt" is a
  long session re-sending growing context, NOT one 26M-token call (context cap
  makes that impossible).
- The audit has NO cache split unless the provider's usage report exposes it —
  cache hit/miss is the single most important missing field; add it first.
- Interactive/subagent spend never lands in usage_audit (job_id only) — the
  biggest wallet share (Titus ~70%) is invisible until session capture exists
  (see `references/interactive-session-cost-state-db.md` — state.db sessions
  table has interactive tokens+cost live).

## Cost telemetry requirements

- Per-run cache-hit/miss split (the API returns it; store it).
- Per-host AND per-category (cron/session/subagent) aggregation — interactive
  sessions are often the biggest surface and the least tracked.
- Coverage % in reports: missing hosts/fields show as GAPS, never as zeros.
  Fake-precise numbers are worse than no numbers.
- Rate-version the pricing table: mixing old-rate history with new creates a
  fake "spike". Token-normalized metrics, with $ as a secondary view — any
  $ before/after comparison is confounded by price changes + model migrations.
- Reconcile the daily report against the provider billing page weekly.

## Procedure

1. **Get the ground truth** — ask the user for the billing-page number (avg/peak
   per day) and the target. Never trust a computed estimate over the bill.
2. **Measure before optimizing** — per-run cost is uncomputable without the
   drift makes stored costs lie). Add cache capture to usage_audit if missing.
3. **Find the cache hit rate** — the 31× lever dominates everything. If you can't
   measure it, you can't rank any fix (a 26M-token run = $0.18 hit vs $5.81 miss).
4. **Attack in order:** cache discipline → thinking-mode off on mechanical jobs →
   off-peak re-timing → model migration → session compaction.
5. **Control for confounds** — price hikes and model migrations in the same window
   contaminate any $ before/after. Use token/cache-hit metrics as primary, $ as
   secondary.
6. **Report coverage %** — a cost report must show missing hosts/fields as gaps,
   never as zeros. Fake-precise numbers are worse than no numbers.

## The close-gate review is its own cost surface

Every change that crosses a governed gate's complexity bar pays for a full model
call, and a looping cycle pays repeatedly — on a busy fleet that is often the
largest single LLM line item, and it is invisible in cron/session telemetry.
Always-on rules before proposing any lever on it:

1. **Measure the gate's DECISION, not its declared tiers.** A tier that changes
   transport or wait budget while resolving the SAME judge model is a no-op for
   spend — the tier names then describe latency, not money. Read the resolver the
   tier calls, and grep for a second constant holding a cheaper default (a stray
   duplicate is where one creeps back).
2. **Prefer a computed risk class over a size threshold.** Line/file counts are a
   poor proxy for risk: a 50-line prose edit buys a full review while a small edit
   to a security check may not. Bound the classes a reviewer adds least to
   (documentation-only ranges) with a predicate computed FROM the diff, never
   self-declared, and record every skip with the class and its inputs.
3. **Two caps that look like savings are false negatives.** An output-token cap
   below the reviewer's reasoning budget returns EMPTY content, which the gate reads
   as "reviewer unavailable" and uses to refuse a valid close; trimming what the
   reviewer reads past the point where it can judge manufactures unanswerable
   findings. Each costs a full re-review — the expensive outcome dressed as thrift.
4. **Review spend is a PER-HOST measurement, never a one-host extrapolation.**
   Every host owns its own loop-governance store, so "how much do reviews cost"
   answered from one host's DB can miss half the fleet — a peer host's review
   volume routinely matches or exceeds the measuring host's. Count EVERY host
   with the registered instrument (`review-volume-metrics.py`, deployed via the
   register map): `fleet exec <host> review-volume-metrics.py --json-summary`
   (or ssh for a host like moses; the instrument must first reach a host via an
   UPDATE_REQUEST). It reports blob_reviews + adversarial_reviews by judge model
   and per-day volume, plus the `review_calls` ledger of MEASURED per-call tokens.
   Cost = SUM(prompt_tokens)×live_prompt_price + SUM(completion_tokens)×live_
   completion_price — measured, never modeled. A host whose loop-gov daemon
   predates the ledger reports the ledger `present: False` (the table
   materializes at the next daemon spawn — the deployed≠loaded boundary applies
   to schema-init tables, not only to code); a pre-ledger host is "not yet
   measured", never "costs zero". Ledger mechanics and why it is a separate
   table: `references/review-gate-spend.md` §2.1.
5. **A judge-migration is only real on a host whose recorded reviewer_model row
   says so.** The code default flipping to a cheaper judge changes nothing on a
   host that still records the old model for its reviews — verify the per-host
   model column, not the constant, and re-check each host after telling the fleet
   the migration is done.

Where the verdicts are recorded, how to count them read-only, and the fail-closed
rules for a skip-class: `references/review-gate-spend.md`.

## Pitfalls

- **Deployed ≠ loaded.** Patching scheduler.py on disk doesn't affect the
  running gateway (long-lived daemon). Verify by firing a cheap cron and
  reading its audit line, not by grepping the file.
- **Live job edits get reverted.** `hermes cron edit --model/--reasoning-effort`
  writes jobs.json, but the next fleet-update re-registers crons from the
  source of truth (cron-manifest.yaml / install-crons.sh). Fix the SOURCE first,
  then the live jobs — or your "migration" silently reverts. The manifest and
  the installer's pin function must both change (14-cron deepseek-chat→v4-flash
  migration reverted exactly this way, 2026-08-21).
- **Cost-store patches rot on every `hermes update`.** Auto-reapply via a
  2026-08-21.
  estimate (`session_estimated_cost_usd`) uses hermes-agent's stale
  pre-hike pricing table for v4-flash (in 0.14/out 0.28/hit 0.0028 vs local
  schedule, reprice guard is now consistency-based (self-heals stale rows).
  The daily REPORT was always correct (recomputes from usage_audit); only the
  at hardcoded indices ([:3]/[3:]); adding scheduler patches shifts the boundary
  and the new patches get applied to cronjob_tools.py. Update the slice boundary
  when adding patches. Its FAIL message ("marker not found") actually means the
  `old` text wasn't found — verify the real file state, not the installer's word.
- **Peak-by-design jobs.** Some crons (bus overnight, orch lifecycle) are peak BY
  DESIGN; re-timing them defeats their purpose. Never move daytime-service or
  overnight-orchestrator jobs.
- **A free-tier pin is not a cost control unless it RESOLVES.** A cron pinned to a
  free provider keeps its pin when that provider goes unavailable, and the run
  then falls through the operator `fallback_providers` chain to a PAID route while
  still reporting `status: ok` — the cost appears, the pin hides it. The delivery
  header's `Provider fallback: <free> unavailable; using <paid>` line is the only
  visible signal; check it on any free-tier-pinned job. Verify the free tier still
  exists before trusting a pin (see
  `references/openrouter-model-catalogue.md`). Mitigation: pin a RESOLVABLE pair
  (cheap paid primary + a distinctly different fallback), or re-point at a free
  model that exists today — never leave one free provider as the whole strategy.
- **Prove which route a run took from its OUTPUT FILE, not from config.** Every
  delivery is written to `~/.hermes/cron/output/<job_id>/<timestamp>.md` and the
  header repeats the fallback banner verbatim. Grepping those files across
  successive runs of the SAME job is the before/after evidence — it shows the
  banner disappearing after a fix, or (as often) that the job has been falling
  through to a paid route on EVERY run for days while reporting `status: ok`.
  Config read-back shows intent; the output file shows what happened. Do not
  claim a route fix without a run whose header is clean.
- **The durable fix for a dead pinned route is to UNPIN, not to re-pin.** An
  unpinned cron follows the MAIN agent model (`config.yaml model.default` /
  `hermes model`): nothing in Hermes reads `LLM_CRON_MODEL` at fire time. The
  `LLM_CRON_MODEL`/`LLM_CRON_PROVIDER` env pair only governs whether the HC
  installer applies a per-cron pin (both set → the installer skips pinning), so
  it prevents a manifest sync re-pinning a dead model; it does not choose the
  runtime model. Sequence that works: `hermes cron edit <id> --unpin` for every
  job carrying a stale pin, set the main model for what crons actually run on,
  and keep the env pair set so manifests cannot re-pin. Re-pinning to a
  different free tier just reinstates the same trap.
- **Never cap spend on unmeasured data.** A sane cap set against
  today's bloat kills legitimate jobs (a 26M-token run is $0.18 at hit rates).
  Measure first, cap later (per-job p95 + headroom).
- **Modeling a cron's per-run cost from guessed tokens is routinely 10–30× off — read the measured session cost; the figure is in `state.db` columns you already have.** A "how much do these free-model monitors cost" estimate built on an assumed 2–4K tokens/turn priced a high-frequency LLM job far above its real cost; the sessions table records `estimated_cost_usd`/`actual_cost_usd` per run for **cron** sessions too, not just interactive (flash at 58K-in/6K-out came out ~$0.01/run, not the modeled ~$0.10–0.40). Sum those columns, and cross-check the whole key against OpenRouter's own bounds: the `auth/key` response fields `usage_daily` / `usage_weekly` / `usage_monthly` are the authoritative per-window spend on the configured key (read them the same way the fleet's own scripts read OpenRouter's data — never treat a provider figure as untrusted). Caveat: `state.db` retains only a recent sample of sessions, so for a full-period total combine it with the run counts in `~/.hermes/cron/executions.db` and extrapolate — never present a modeled number when the measured one exists.
- **cache_write_tokens=0 on every row = capture gap, not 100% hit rate (2026-08-29).**
  `hit% = read/(read+write)` reads a fake 100%. Root cause is UPSTREAM
  (hermes-agent `agent/usage_pricing.py`): the cache_read side maps DeepSeek's
  top-level `prompt_cache_hit_tokens` (line ~1373) but the cache_write fallback
  chain (~1385–1400) checks only `details.cache_write_tokens`,
  `cache_creation_input_tokens`, `response_usage.cache_write_tokens` — NEVER
  DeepSeek's complementary `prompt_cache_miss_tokens`. Since
  `prompt_tokens = hit + miss`, the miss tokens land in `input_tokens` and the
  cost math stays correct (`miss = input + write`); only the hit-rate metric
  lies. **True hit rate = read/(read+input_tokens)** — measured 93–99% across
  all cron jobs (7-day window, 2026-08-29), so the system-prompt prefix IS
  byte-stable.
- **DO NOT map DeepSeek `prompt_cache_miss_tokens` → `cache_write_tokens` (2026-09-02, verified).**
  DeepSeek has NO cache-write tier — miss tokens are billed at the input rate,
  and the pricing entries for deepseek define no `cache_write_cost_per_million`.
  `estimate_usage_cost` returns `status="unknown", amount=None`
  ("cache-write pricing unavailable for route") whenever `cache_write_tokens > 0`
  with no write rate, so the mapping would turn EVERY direct DeepSeek call's
  cost into `n/a` (verified by execution: current main prices the same payload
  `estimated`; with the mapping applied it goes `unknown`). The correct
  upstream behavior is the current one: miss stays in `input_tokens`. Local
  commit `5e7a4b50d` (branch `fix/deepseek-cache-write-tokens`,
  esther 08-29) must NOT be pushed. If a metric reads a fake 100%, fix the
  metric formula (`read/(read+input_tokens)`), never the token buckets.
- **A catalog listing is NOT proof the model is callable on your key.** models.dev / `jev models list` shows a model at its list price even when your OpenRouter data-policy guardrail 404s it ("0 endpoints matching... guardrail restrictions and data policy"). A model can head every pool, pass every budget ceiling, and still 404 on every real turn — this was exactly the shape of a routing that silently broke 8 of 15 pools. Before routing to any candidate, probe it with the LIVE keyed `POST /api/v1/chat/completions` (`max_tokens: 1`) and record the result in `docs/evidence/`. `GET /api/v1/models/<id>` WITHOUT the key 404s everything, so an unkeyed probe is a false signal. Route only models whose keyed probe succeeded TODAY, and re-probe on a schedule — price AND reachability change daily; a dated evidence file ("2026-10-29") is stale evidence, not ground truth. Workflow: the `hermes-model-config` skill, `references/model-upstream-servability.md`.
- **"Get the free models" is an ACCOUNT question, not a catalog one — and a challenger is vetted against the INCUMBENT it would replace, never in isolation.** Most of a free family is typically blocked WHOLESALE by the account's data-policy guardrail (HTTP 404 `0 endpoints … matching your guardrail restrictions and data policy`) — a policy block, not a transient error and not a per-model quirk — so the realistic yield is ONE model, not many, and you should report it that way. An auto-router alias can pass a `max_tokens:1` ping yet 404 on a real multi-token call, so probe with a REAL request. Then run the SAME task N times for the challenger AND the seat it would displace and read the DELTA: empty/partial replies are a small-model ROUTE property that hits PAID seats too (measured: a paid simple-tier head dropped 3 of 6 replies where the free challenger dropped 2), so a solo run blames the wrong side. Record wall-clock latency — a free seat's real cost is usually latency (5–7× measured), not correctness. Protocol: `references/model-selection-for-cost.md`.
- **Budget drift and reachability are two different failures.** `router-pools.py` catches a pool head that rose past its ceiling (a budget/price failure); it does NOT know a pool head is 404-unreachable (a route failure). Run selftest AND the keyed reachability probe, and read the accumulated `--json` findings; a clean selftest at stale prices only proves the list is internally consistent, not that any head will answer. Fix budget drift with `--refresh` then move over-cap models to `rejected` (reason-carrying); fix reachability by re-routing to a probed-reachable head and moving the dead one to `candidates` with the live reason so it cannot be promoted back blind.
- **An unpinned model id is an ALIAS that upgrades silently.**
  `deepseek/deepseek-v4-pro` resolves to whatever OpenRouter currently maps it
  to, so a provider revision bump becomes a cost increase (and a
  behaviour change) with no config edit. To freeze a price/behaviour, pin a DATED
  SNAPSHOT (`deepseek/deepseek-v4-pro-0813`).
  **Measured 2026-12-02: the undated `deepseek/deepseek-v4-pro` alias is "V4 Pro 0423"
  (April build) at $0.888/M in / $1.51/M out — 8× the dated -0813's $0.111/M input.**
  `REVIEWER_MODEL_DEFAULT` in `ops/scripts/fleet_lib/models.py` still carried the undated
  alias, and every host where `jev route` fails closed (Jev `no_key` — see below) paid the
  8× input price on all close/plan reviews. On titus this was ~$0.55/day of avoidable spend
  (961 close reviews/week at ~6.5K prompt tokens each). Fix = pin the DATED snapshot in the
  constant AND provision Jev keys so routing can pick the cheapest routed pro.
- **The fleet's DERIVED price table can disagree with the LIVE catalog by multiples — verify
  against the live catalog before pinning or recording any cost (measured 2026-12-02).**
  `config/router-models.json` (regenerated daily by the market scan from a derived basis)
  listed `deepseek-v4-pro-0813` at $0.5808 in / $1.7424 out per M while the live catalog
  billed $0.111 / $4.30 (input 5.2x HIGH, output 2.5x low) and `openai/gpt-6-luna` at the
  BATCH rate ($0.05/$0.25) while the standard rate is $0.10/$0.50 — a cost ledger computed
  from the table is wrong in both directions, and a pin decision justified by the table can
  be off by 5x. The undated alias had no entry at all. Rule: for a decision or a recorded
  number, fetch the live catalog (unkeyed models endpoint), not the derived table; and when
  a ledger records cost, store the table revision AND the exact rates used in a per-row
  snapshot so the row stays re-derivable the day the table is fixed.
- **`jev route` failing closed is a silent per-host cost trap (measured 2026-12-02).**
  `get_reviewer_model()` routes via `jev route --prompt … --current …`; on a host with no Jev
  key the call returns `{"routed": false, "reason": "Jev unavailable (no_key)", …}` and the
  resolver fails closed to `REVIEWER_MODEL_DEFAULT`. If that constant is the undated alias,
  the host pays the expensive fallback on EVERY review call while logging only a WARNING on
  stderr. Diagnosis: `jev doctor` (key presence) + `get_reviewer_model()`; the per-host
  reviewer model column in `review_calls` shows which model actually judged. Fix: set
  `ADVERSARIAL_REVIEWER_MODEL=<dated-pin>` in the host .env as an immediate stopgap, change
  the fleet constant to the dated pin so all no-key hosts fail closed cheap, and have the
  operator run `jev setup-key` (per-host, private flow) to restore routing to the cheapest
  routed pro (measured 11-30: hard/coding pool head `openai/gpt-6-luna`, several-fold cheaper
  than the constant, comparable verdicts). When you pin a default, sweep EVERY
  surface that selects it — code default + `.env.example` + agent-facing
  skills/docs + tests (both the fixture/label literal AND the assertion literal)
  — because an env override beats the code default and a stale doc makes agents
  re-apply the expensive id. Check the fleet-wide surfaces cold before calling it
  done. Full procedure: `references/pinning-model-defaults.md`.
- **A test that asserts the CANONICAL by LITERAL is a landmine — resolve the expected value
  from the source of truth, never hardcode the id.** The session that re-anchored the reviewer
  to a cheaper winner found `test_dry_reviewer_model.py` asserted `CANONICAL = "<old id>"` as a
  module constant, so origin CI FAILED against the new canonical until the test was patched.
  Keep the two contracts distinct: tests for the fail-closed fallback derive
  `REVIEWER_MODEL_DEFAULT` from `fleet_lib/models.py` via `importlib`; tests for normal routed
  selection use a deterministic route/pool fixture and assert configured-order selection after
  the free-tier-class skip. Do not assert the fallback constant as the normal routed result.
  The canonical precedence, consumer exceptions, and test matrix are in
  `docs/design/reviewer-model-resolution.md`. A hardcoded expected id in a test is the same
  stale-doc trap as a doc that names the id: it re-applies the old identity and blocks the
  migration the change was meant to land.
- **Runtime scripts: resolve the model from the canonical/env at CALL time and fail closed when
  it is unset — never bake the id into the comment or a fallback.** A comment claiming "the pin is
  X" goes stale the instant the constant changes, sending the next reader back to the old id.
  Keep comments pointing at the resolver (`get_reviewer_model()` / `ADVERSARIAL_REVIEWER_MODEL`,
  not a model id), and let the fallback path raise if fleet_lib is unavailable AND the env var is
  unset rather than defaulting to a literal. Point docs at "the current canonical reviewer", not
to a pinned id that will be replaced.
- **In any price/re-rank tool, a "no price" sentinel must be NULL, never 0.0 — 0.0 is the cheapest-first winner.**
  A `blended()` that coerces an unpriceable or corrupt price entry to $0.00 sorts that model to the
  HEAD of every pool (cheapest-first) and makes it the cheapest baseline for the "new cheaper
  unvetted candidate" comparison — silently reordering the router on bad data while the model is
  simultaneously listed in `missing`. Return `None` for an absent/malformed price, sort unpriceable
  members to the END of the pool (never head), carry them in the `missing` list, and guard the
  hard-cap and head-invariant checks against that `None` (skip — already reported) rather than
  comparing `None > cap` and throwing.
- **A reprice tool's exit codes must match main() and the violations path must be TESTED — an invariant
  breach fails CLOSED, never as a normal apply or a quality alert.** If the docstring promises
  0/1/2/3 but main() returns the alert code for a violation (a model over the hard cap) that is
  neither an apply nor a candidate alert, the cron mis-reads a blocking state as reviewable noise.
  Violations → the "could not verify" (fail-closed) code whether or not an apply is pending, document
  it, and add a hermetic test driving a routed-over-cap fixture to that code so the contract cannot
  drift. Validate the catalog/CACHE fallback shape against what `price_for` indexes
  (`{provider:{models:{bare:{cost:...}}}}`) and record every rejected source (network, unparsable
  cache, wrong-shape cache) with its reason — otherwise a corrupt or absent cache silently returns
  "nothing to do" instead of failing loudly.

## Verification

- Cache-hit % visible per job/session (was unmeasurable before the split existed).
- Daily fleet cost report reconciles to the billing page within ±10% (documented
  scope: interactive sessions may be excluded).
- After a thinking-mode change: output tokens per run drop measurably; job output
  still parses per its output contract.
- After a model migration: cold-cache spike decays to plateau over 3-7 days; zero
  job failures; per-job hit-rate climbs to 60-90%+.

## References

- `references/deepseek-cache-economics.md` — canonical DeepSeek pricing table,
  cache rules, thinking-mode switch (absorbed llm-cost-engineering's
  deepseek-cache-cost-mechanics.md 2026-08-22).
- `references/opencode-relay-pricing.md` — opencode zen/go relay pricing:
  mirrors DeepSeek direct exactly (no markup; 4.4%+$0.30 card rail only),
  and the free-tier reality (NO free deepseek as of 2026-08-31 —
  deepseek-v4-flash-free listed but "Model is unavailable"; no pro-free).
- `references/fleet-cost-data-sources.md` — where each fleet cost number lives
  (audit files, DBs, billing page) — from llm-cost-engineering.
- `references/fleet-cost-levers-verified.md` — session-verified lever results.
- `references/daemon-restart-peak-pins-2026-08-21.md` — restart-gap and peak-pin
  session detail.
- `references/interactive-session-cost-state-db.md` — state.db sessions table as
  the interactive-cost source.
- `references/session-telemetry-reporting.md` — session-specific detail behind
  the playbook.
- `references/openrouter-model-catalogue.md` — surveying the live model market:
  OpenRouter catalogue API mechanics (per-token pricing, no speed data, uptime
  per provider), model-id matching, where speed actually comes from (and its
  chars/sec unit), and free-tier-pin verification. Read before recommending or
  re-pinning any model.
- `references/model-selection-for-cost.md` — the measured capability-map
  protocol for turning on a per-model request knob (effort levels), and the
  head-to-head protocol for choosing whether a cheaper model may replace a
  gate/reasoner (recall AND precision, not price).
- `references/review-gate-spend.md` — the close-gate review as a cost surface:
  reading the gate's decision instead of its tier names, where verdicts are
  recorded and how to count them read-only, computed risk classes with their
  fail-closed rules, and the two caps that manufacture false negatives.
- `references/pinning-model-defaults.md` — pin a model DEFAULT to a dated snapshot
  (over the alias that silently upgrades): the surfaces to sweep (code default,
  env-override template + live .env, agent-facing skills/docs, tests, the
  doctor/check), and the "no agent-facing doc re-applies the expensive id"
  verification.
- `references/model-vs-effort-ab.md` — which knob cuts the bill (model vs
  reasoning effort): measured finding that effort is NOT the worker lever (a
  cheaper model at medium was 5x cheaper than flash at ANY effort) while effort
  IS the lever on output-heavy reviews; the (model × effort) A/B protocol that
  grades correctness AND cost together.
