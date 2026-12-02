# Model-cost fixes — measured evidence & worker-side changes (2026-12-02)

Cycle: `fleet-model-cost-fixes-2026-12-02` (#10885), agent titus. Independent
review of the proposal: cycle #10877 (CLEAN, 0 findings).

## 1. The defect, measured

`get_reviewer_model()` on titus resolved to **`deepseek/deepseek-v4-pro` (undated)**
for every review call. Root cause, reproduced:

```
$ jev route --prompt "<REVIEWER_ROUTING_PROMPT>" --current openrouter:deepseek/deepseek-v4-pro
{"routed": false, "model": "openrouter:deepseek/deepseek-v4-pro",
 "reason": "Jev unavailable (no_key)", "policy": "route-2", ...}
```

- `jev` is installed (v0.25.1) but has **no API key** on this host → `jev route`
  returns no `tier`/`specialty` → `route_reviewer_model()` fails closed to
  `REVIEWER_MODEL_DEFAULT` = `deepseek/deepseek-v4-pro` (`ops/scripts/fleet_lib/models.py:132`).
- Live OpenRouter pricing (fetched 2026-12-02):
  - `deepseek/deepseek-v4-pro` (undated) = **"V4 Pro 0423"**: in **$0.888/M**, out $1.51/M
  - `deepseek/deepseek-v4-pro-0813` (dated, operator-pinned 2026-11-10): in **$0.111/M**, out $4.30/M
  - `openai/gpt-6-luna` (hard/coding pool head, measured 11-30 comparable): in $0.05/M, out $0.25/M
- Impact on titus (loop-governance.db `review_calls`, 7 days to 2026-12-02):
  961 close reviews (~6.5K prompt tokens each) + ~155 plan reviews ≈ $8.5/7d ≈ **$1.2/day**,
  of which ~$0.55/day was the 8× input premium on the undated alias.

## 2. Worker-side change (titus, applied)

`~/.steadfaste-fleet/.env` (repo-symlinked host env file, gitignored):

```
ADVERSARIAL_REVIEWER_MODEL=deepseek/deepseek-v4-pro-0813
```

Verified post-change:

```
get_reviewer_model()  = deepseek/deepseek-v4-pro-0813   # heavy tier: close gate, plan reviewer, deepseek MCP
get_reviewer_default() = deepseek/deepseek-v4-pro        # light tier: routing contract unchanged (intentional)
```

Effective immediately for every review call on this host (env file read from
disk per call by loop-gov-mcp / adversarial-review). Expected saving: ~$0.55/day
on titus; the fleet constant change (below) roughly doubles that fleet-wide.

## 3. Cache-economics correction (measured)

The skill's historical "31× cache spread" no longer holds at live rates
(2026-12-02): `deepseek-v4-flash-0731` cache-read $0.035/M vs input $0.048/M
(~23% off); `qwen3-coder-30b-a3b-instruct` cache-read ≈ $0.034/M (~50% off,
no `input_cache_read` field on the live API). Re-sent context is only 23–50%
cheaper than fresh input today. The dominant lever is now **total context
re-sent**, not the hit/miss ratio.

## 4. Fleet-wide mechanical fix — needed from orchestrator (not applied by worker)

| # | Change | File (orchestrator-only) | Why |
|---|---|---|---|
| 1 | `REVIEWER_MODEL_DEFAULT` → `deepseek/deepseek-v4-pro-0813` | `ops/scripts/fleet_lib/models.py:132` | Every no-key host fails closed to the dated pin (8× cheaper input) instead of the undated alias. Propagates via fleet-update. |
| 2 | Provision Jev keys per host (`jev setup-key`, operator private flow) | host-level | Restores routing → cheapest routed pro (gpt-6-luna, ~7× cheaper than -0813 for close reviews); honors the 2026-11-30 "don't pin, route to cheapest pro" directive. Then remove the titus env override to let routing win. |
| 3 | Light-tier default: `get_reviewer_default()` also falls to the undated constant when routing fails | product decision (docs/design/reviewer-model-resolution.md contract) | Light-but-complex judge surface; same alias trap, smaller volume. |
| 4 | `review_calls` cost + price-snapshot capture | `mcp-servers/loop-gov-mcp.py` | Token-only ledger today; cost is re-derived by hand from live prices. |
| 5 | Lever B (diff-derived review tiers) | gate (plan-only since 2026-10-18) | 137 close reviews/day on titus; docs-only/trivial commits should skip or light-review. |

## 5. Other worker-side notes

- Langfuse compose on titus: ClickHouse mem_limit trimmed 6g → 3g to match the
  existing `clickhouse-config.d` tuning (per-query 1.5GB, caches capped). Stack
  not started this cycle (visibility only, not savings; 16GB host).
- `config/router-models.json` prices are regenerated wholesale by the daily
  orch-model-market-scan (its output is the source of truth) — hand edits would
  be clobbered; the scan's models.dev basis also drifts from live OpenRouter
  billing (e.g. -0813 listed $0.58/$1.74 vs live $0.111/$4.30). Leave to the
  orchestrator; note in `docs/design/` for the scan owner.

## 6. Evidence commands (re-runnable)

```
python3 - <<'PY'   # reviewer resolution
import sys; sys.path.insert(0,'/Users/luke/steadfaste-fleet/ops/scripts')
from fleet_lib import models as M; print(M.get_reviewer_model())
PY
jev route --prompt "<REVIEWER_ROUTING_PROMPT>" --current openrouter:deepseek/deepseek-v4-pro
sqlite3 /Users/luke/.steadfaste-fleet/data/loop-governance.db \
  "SELECT source, reviewer_model, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens) FROM review_calls WHERE ts >= '2026-11-25' GROUP BY source, reviewer_model;"
# live pricing: GET /api/v1/models from the provider's public catalog (unkeyed) → pricing for the ids above
```
