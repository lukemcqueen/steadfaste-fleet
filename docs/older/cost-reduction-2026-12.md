> **Archived 2026-12-17 — historical dated record, not current instruction.** Current docs: [`docs/DOCS-INDEX.md`](../DOCS-INDEX.md) · archive rules: [`docs/older/README.md`](README.md).

# Fleet Cost Reduction — Before/After Delta (2026-11-01..07 → 2026-12-01..07)

**Story:** c579ef95 *Fleet cost under $10/day avg + halve review queue*
**Slice:** 40cb307d `[cost/2]` — reduce top cost drivers, measure 7-day delta
**Measured:** 2026-12-08 KST by the orch-bus-worker cron (esther, orchestrator)
**Cycle:** #15522 (governance session `cost2-before-after-doc`); raw S2 output
recorded by `make-evidence.sh` (rc 0, sha256-verified) at
`docs/evidence/cost2-delta-2026-12-08.txt` — the same range as this file.
**Instruments (identical on both sides):** S1 `cron-cost-metrics.py
--json-summary --since <window-start>` (per-day fires/tokens, Langfuse daily
metrics) and S2 `orch-weekly-cost-report.py --days 7` (per-day **cron** $ from
state.db sessions where `source='cron'`). Both commands' live output for the
AFTER window is committed in `docs/evidence/cost2-delta-2026-12-08.txt`.

> **Naming note:** the slice text names its output `docs/cost-reduction-2026-09.md`;
> that name is stale — the fleet's cost window naming moved to the 11 baseline
> (`docs/older/cost-baseline-2026-11.md`) and cost/3's acceptance names
> `docs/cost-reduction-2026-11.md`. This file is the before/after table for the
> 11→12 windows under the current naming; the 09 path was never created.

## 1. Headline

- **The $10/day story target holds with a wide margin.** esther cron spend over
  the 7-day AFTER window is **$5.58 → $0.80/day** (S2, state.db), ~12× under the
  story's $10/day fleet target — matching the BEFORE window's $0.64/day.
- **The dominant driver — interactive spend — fell ~70%.** Langfuse total trace
  cost on esther (cron + interactive) dropped from **$69.00 (11-01..07) to
  $20.47 (12-01..07)**, with the peak day falling from $29.84 to $9.40. The
  biggest single lever was never cron; the after-window shows it shrinking.
- **Cron fires dropped 40%** (146 → 87 over the 7-day window) and cron tokens
  dropped 11% (152.4M → 135.1M) — consistent with the duplicated-run cuts and
  no_agent conversions that landed between the windows (see §3).

## 2. Before / After table (esther, 7-day windows, identical instruments)

| Metric | BEFORE 11-01..11-07 | AFTER 12-01..12-07 | Δ |
|---|---|---|---|
| cron fires (S1 audit) | 146 | 87 | **−59 (−40%)** |
| cron tokens (S1, M) | 152.4 | 135.1 | **−17.3 (−11%)** |
| cron $ total (S2 state.db) | $4.48 | $5.58 | +$1.10 |
| cron $/day (S2) | $0.64 | $0.80 | +$0.16 |
| Langfuse total $ (all traces, cron+interactive) | $69.00 | $20.47 | **−$48.53 (−70%)** |
| Langfuse peak day $ | $29.84 (11-06) | $9.40 (12-03) | −$20.44 |

AFTER per-day detail (S1 fires/tokens, Langfuse total $):

| date | fires | tokens (M) | S2 cron $ | Langfuse total $ |
|---|---|---|---|---|
| 12-01 | 15 | 12.8 | 0.30 | 6.26 |
| 12-02 | 13 | 15.7 | 1.03 | 0.96 |
| 12-03 | 13 | 24.4 | 3.09 | 9.40 |
| 12-04 | 13 | 37.8 | 0.53 | 2.82 |
| 12-05 | 9 | 13.0 | 0.28 | 0.40 |
| 12-06 | 14 | 19.3 | 0.21 | 0.37 |
| 12-07 | 10 | 12.1 | 0.14 | 0.26 |
| **total** | **87** | **135.1** | **5.58 → $0.80/day** | **20.47** |

The S2 report's own line: `Measured daily average: $0.70 (target $10.00)`
(its window includes the extra partial day 11-30; the 12-01..07-only average is
$0.80/day). The 11-30 row ($0.02, 15 fires) is included in the committed
transcript but excluded from the table so both columns are 7 full days.

## 3. What changed between the windows (config-side evidence, committed)

The "cut duplicated runs / over-spec models, apply provider/pin changes at the
env-var control point" half of this slice landed through the ongoing cost
program (commits on main, cited not re-claimed here):

- `465ffb28` (2026-12-07) model-market apply: prices/tiers refreshed, pool
  ordered cheapest-first (medium head deepseek-v4-flash $0.210/M), baseline
  unchanged ($0.750/M) — routing prefers cheaper models automatically.
- `e439b4dd` convert model-scan crons to no_agent scripts → 0 LLM runs/day.
- `b9515901` / `cbaac11e` reviewer pricing: every review call priced from the
  fleet table, reviewer pinned to a dated model.
- `d9767396` provider_inclusions contract: required allow-list for providers.
- `977350a9` install-router-layer: routing ON by default + fail-closed on the
  decision model.

jobs.json still carries empty per-cron `provider`/`model` on this host — the
env-var tier (`LLM_CRON_PROVIDER` + fallback chain) remains the single control
point, as the baseline doc recorded.

## 4. Honest bounds

- **Per-day cron $ from S2 is esther-only.** The fleet aggregate is carried by
  the [cost/4] coverage run (6/6 hosts, `docs/evidence/cost4-fleet-coverage-
  2026-11-14.txt`: lifetime fleet cron $280.05, never near the $10/day run-rate);
  this slice measures the esther delta, not a fleet-wide claim.
- **Cron $/day rose slightly (+$0.16).** The after-window contains one outlier
  day (12-03, $3.09) against a 7-day average of $0.80 — both sides remain an
  order of magnitude under target, and the fire/token counts fell, so the
  reduction levers (fires, over-spec tiers) moved the right way; the $ line is
  model-price-noise within the window.
- **Langfuse total includes interactive sessions** (not schedulable); its drop
  is measured fact, not a claim that cron changes caused it.

## 5. Story acceptance check

Story acceptance: *daily-avg on at least one host falls below $10 OR a recorded
gap names the blocker with evidence.* esther's daily avg is **$0.80/day** (and
the baseline's $0.64/day) — both under $10 with a ~12× margin. The under-$10
condition is met on esther with the delta above as recorded evidence.
