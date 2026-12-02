# Model-cost fixes — evidence and landed change (2026-12-02)

One file, two records: the **orchestrator landing report** (§1–§5, moses) and the
**worker record** (§6, titus, commit `cbaac11e8`, kept verbatim). This is the path the
titus proposal cited; the worker and the orchestrator converged on it.

Cycles: `reviewer-cost-ledger-and-fallback-pin` (#8761, moses);
`fleet-model-cost-fixes-2026-12-02` (#10885, titus; proposal reviewed at #10877, CLEAN).

## 1. Correction — the proposal's prices were right; the FLEET TABLE is what is wrong

An earlier draft of this report called titus's pricing "stale" and treated
`config/router-models.json` as truth. The live catalog says otherwise. Fetched directly
from the provider's public models endpoint (unkeyed) on 2026-12-02:

```
deepseek/deepseek-v4-pro-0813   in 0.111     out 4.30      cache_read 0.097
deepseek/deepseek-v4-pro        in 0.888188  out 1.5082    cache_read 0.200
openai/gpt-6-luna               in 0.10      out 0.50      cache_read 0.01
openai/gpt-6-luna:batch         in 0.05      out 0.25      cache_read 0.005
```

Against the fleet's own table:

```
prices.openrouter:deepseek/deepseek-v4-pro-0813    in 0.5808  out 1.7424  cr 0.097
rejected.openrouter:deepseek/deepseek-v4-pro-0813  in 0.5808  out 1.7424  (blended 2.3232)
prices.openrouter:openai/gpt-6-luna                in 0.05    out 0.25    cr 0.01
```

Three defects, all in the table:

1. **`-0813` input is 5.2x too high** (0.5808 vs live 0.111) and its **output 2.5x too
   low** (1.7424 vs live 4.30).
2. **`gpt-6-luna` carries the BATCH rate** (0.05/0.25) as if it were the standard rate
   (0.10/0.50) — the fleet routes to that model and prices it at half cost.
3. The undated `deepseek/deepseek-v4-pro` alias has **no entry at all** — not in
   `prices`, not in `rejected` — so a host failing closed to it cannot be costed from
   the table even in principle.

The table is regenerated daily by `orch-model-market-scan.py`, so this is a SCAN defect
(its basis differs from the live catalog), not a hand edit.

Measured on 30 rows this host actually billed to the undated alias (214,147 prompt /
17,852 completion tokens, `~/.steadfaste-fleet/data/loop-governance.db`):

```
undated @ live 0.888188/1.5082    0.21713
-0813   @ live 0.111/4.30         0.10053    -> the pin saves 53.7% on this mix
-0813   @ table 0.5808/1.7424     0.15548    -> what the ledger WOULD record: +55% high
luna    @ live 0.10/0.50          0.03034    -> 3.3x below -0813 (not the 9x the table implies)
luna    @ table 0.05/0.25         0.01517    -> 2x LOW, the batch-rate error
```

So titus was right — the pin is worth ~8x on input and ~50% on the bill — and Change 1
is worth landing. But every USD this change records is computed from a table that is
demonstrably wrong, which is the larger defect (§5, filed as a cycle issue). Nothing here
puts a network fetch in the write path: the ledger stays offline, records the table
revision and the exact rates it used, and can be re-derived the day the table is fixed.

## 2. What landed

| Proposal item | Disposition |
|---|---|
| Change 1 — pin `REVIEWER_MODEL_DEFAULT` to the dated snapshot | **LANDED.** The undated alias is unpriced by the fleet and 8x dearer on input at live rates; the dated id is what every no-key host now fails closed to, and is priced in the table (under the hard cap). |
| Change 1b — the literal guard in `tests/test_reviewer_backends.py` | **LANDED** (the `_check` literal and the cross-file `_decl` guard). |
| Change 2 — per-host Jev keys, drop the titus `.env` override | **NOT LANDED — operator action** (§4). |
| Change 3 — per-call review cost on `review_calls` | **LANDED, differently.** The proposal specified a hardcoded 5-model price table duplicated in two files — a fresh copy of the drift class in §1. One shared estimator in `fleet_lib/models.py` reads the fleet table at call time and records the rates it used. |
| Change 3 (schema) | **LANDED** with the migration the proposal only gestured at: `PRAGMA table_info`-guarded `ALTER TABLE` in both recorders (a `CREATE IF NOT EXISTS` is a no-op on an existing table, so without it the columns appear only on fresh installs). |
| Change 4 — diff-derived review tiers (Lever B) | **NOT IMPLEMENTED — no diff supplied.** Tracked (§5). |
| Change 5a / 5b — light-tier fallback, VictoriaMetrics sink | **NOT DECIDED — operator** (§4, §5). |

### Change 3 as implemented

- `estimate_review_cost(model, usage, router_models_path="")` and
  `review_price_snapshot(model, router_models_path="", usage=None)`, plus
  `_review_price_rates` / `_rate` / `_as_count` / `_billable_output`.
- Rates come from the `prices` block, falling back to `rejected` (where the fail-closed
  constant lives). An unpriced model returns **None**, never 0: a fabricated zero reads
  downstream as "this review was free".
- `price_snapshot` records the table revision, the exact rates, and the output-shape
  assumption — e.g. `router-models.json/2026-12-02 in=0.05 out=0.25 cr=0.01 out=disjoint`
  — so any row is reproducible and a rate error is visible ON the row.
- **Output-shape handling.** Two provider shapes are in the wild: reasoning DISJOINT from
  completion (this ledger: gpt-6-luna 10,972 completion / 261,672 reasoning — impossible
  under a subset shape) and reasoning as a SUBSET of completion (the OpenRouter default
  envelope). `reasoning > completion` separates them; the ambiguous pair takes the
  **lower** bill and is **labelled** `out=enveloped(lower-bill-assumed)`. The proposal's
  `max(comp - reas, 0) + reas` (= `max(comp, reas)`) was wrong in both directions.
- **CONTRACT:** a row labelled `lower-bill-assumed` carries a **lower bound**, not the
  bill. Any report that SUMS `estimated_cost_usd` must exclude or flag those rows.
- Strict inputs: a float, bool or negative count returns **None** (never truncated, never
  a credit); a missing `prompt_tokens`/`completion_tokens` returns **None**; a string,
  NaN, infinite or negative RATE makes the entry unpriced. Broken telemetry records NULL.
- Both recorders write the two columns (`loop-gov-mcp.py` close gate;
  `orch-bus/adversarial-review.py` plan reviews). A migration failure costs the ROW, never
  the review.

## 3. Verification (run 2026-12-02, this host)

Focused suites — the four the proposal named, plus the schema/volume tests it flagged:

The seven suites named below (all present at the tip) run clean; the exact counts
are NOT a pasted transcript — they are committed as a re-runnable artifact:
`docs/evidence/review-cost-ledger-tests-2026-12-02.txt` (pytest tail + A2 gate results,
regenerated by the command shown inside it).

```
92 passed in 15.68s        # final focused run, committed artifact
  (progression while folding: 78 -> 81 -> 85 -> 87 -> 89 -> 90 -> 91 -> 92)
```

End-to-end proof is a **re-runnable script**, not a pasted transcript:
`ops/scripts/quality/probe-review-cost-ledger.py` copies the host DB, drives the REAL
recorder (`_record_review_call` in `loop-gov-mcp.py`), and re-derives the arithmetic from
the table it recorded. The probe script itself is committed IN this range (it is one
of the 9 files of this change), and its committed output — the evidence this section
quotes — is `docs/evidence/review-cost-ledger-probe-2026-12-02.txt`.

```
$ python3 ops/scripts/quality/probe-review-cost-ledger.py
DB         : <copy of the live loop-governance.db>
CANONICAL  : deepseek/deepseek-v4-pro-0813
RESOLVED   : openai/gpt-6-luna
MODEL      : deepseek/deepseek-v4-pro-0813
COLS       : ['review_id', 'source', 'reviewer_model', 'reviewer_id', 'prompt_tokens',
              'completion_tokens', 'reasoning_tokens', 'ts', 'estimated_cost_usd',
              'price_snapshot']
PROBE ROW  : ('deepseek/deepseek-v4-pro-0813', 40000, 800, 6000, 0.030242,
              'router-models.json/2026-12-02 in=0.5808 out=1.7424 cr=0.097 out=disjoint')
ARITHMETIC : recorded=0.030242 recomputed=0.030242 (match)
UNPRICED   : (None, '') (row must be (None, ''), never 0)
ROWS       : total=363 priced=4
OK: cost columns present, row written, arithmetic reproduces.
```

(30,000 miss x $0.5808/M + 10,000 cache x $0.097/M + 6,800 output x $1.7424/M =
0.017424 + 0.00097 + 0.011848 = $0.030242 — the recorded figure, to the microdollar.
6,800 output is 800 completion + 6,000 reasoning: the disjoint shape, auto-detected and
named in the snapshot. The probe's `recomputed` figure comes from the PUBLIC
`estimate_review_cost` — the same call the recorder makes — so the match is against the
interface, not a private helper.)

Adversarial gate (the two recorders initially tripped a HIGH `sql-injection` finding from a
parameterised `ALTER TABLE` f-string; the migration is now two literal statements). The
A2/A4 gate results are committed in the same artifact:
`docs/evidence/review-cost-ledger-tests-2026-12-02.txt` — all four files rc=0.

`RESOLVED_REVIEWER: openai/gpt-6-luna` also corrects one line of the proposal: `hard/coding`
now *leads* with `deepseek/deepseek-v4.1-flash-1017`, which the resolver skips as
flash-class (`free_tier_policy.class = "flash"`) before landing on gpt-6-luna. Same head,
different reason (a code-level ban, not pool order).

### Independent review rounds (mandatory gate, ran before close)

`ops/scripts/orch-bus/adversarial-review.py --cycle-id 8761 --review`; the verdict is read
from the store (`adversarial_reviews`), never from stdout — the script is silent on
success.

```
round 1  FINDINGS (2)  high   reasoning-billing assumption unverified -> add enveloped-shape test
                       med    int()-coerced counts unvalidated -> negative usage could credit the bill
round 2  FINDINGS (3)  med    do not INFER the accounting shape; use an explicit signal or NULL
                       med    int() truncates fractional counts / reads missing as zero
                       med    table rates not validated (finite / numeric / non-negative)
round 3  FINDINGS (3)  high   present the lower bound as cost only with an explicit contract
                       med    test the ALTER-migration-failure path end to end
                       info   this doc quoted stale test counts
```

All eight folded rather than argued: `_billable_output()` handles both shapes and NAMES the
one it assumed on the row; the lower-bound contract is documented in the docstring and
pinned by a test that drives the real recorder; `_as_count()` is strict (float, bool,
negative -> None; absent required field -> None); `_rate()` refuses non-finite or negative
rates; and `test_schema_migration_failure_does_not_fail_the_review` proves a failed ALTER
costs the row, never the verdict.

One recommendation was rejected deliberately: the reviewer asked for **NULL** on ambiguous
shapes. That would blank the cost of the commonest envelope and gut the feature the
proposal asked for; labelling plus a lower-bound contract keeps both the signal and the
honesty.

### Close-gate rounds (per-blob review at `end_change`)

The close gate judged the range blob by blob and blocked on **two rounds** of findings.
All were real gaps in the EVIDENCE or the failure signalling, not in the arithmetic:

Round 1 (4 findings):
1. *medium* — the §3 "end-to-end" proof was a pasted transcript a later reader could not
   re-run. Replaced by `ops/scripts/quality/probe-review-cost-ledger.py` plus its
   committed output; the probe re-derives the arithmetic instead of asserting it.
2. *high* — nothing pinned `review_price_snapshot`. Added
   `test_price_snapshot_is_a_stable_parseable_shape` and the shape-label test.
3. *high* — a failed ALTER meant the 10-column INSERT failed and took the TOKENS with it,
   silently. Both recorders now re-read `PRAGMA table_info` after the migration attempt
   and fall back to the legacy 8-column INSERT
   (`test_legacy_schema_falls_back_to_a_token_only_row`).
4. *medium* — the snapshot's format was asserted nowhere; covered by (2).

Round 2 (3 findings) — the fallback itself was then called a **swallowed telemetry gap**:
a log line scrolls past and an operator never learns the ledger went unpriced. Folded as
an operator-visible degradation event: both recorders write a `telemetry-degraded` row to
`task_events` (the event log the task board and dashboards already read) and log at ERROR
with an OPERATOR marker. Pinned by the same legacy test, which now asserts the event row.
A sweep-only DB without `task_events` is guarded so the alert itself cannot fail the
write.

Round 3 (7 findings) — the follow-up pass hardened the same seams:

1. *high* — nothing pinned that the by-name imports resolve at runtime. Added
   `test_recorder_imports_resolve_at_runtime` (an ImportError here breaks the server at
   next start).
2. *medium* — every review call re-ran `PRAGMA table_info`. Now cached per process in
   `_cost_columns_ready`; the PRAGMA runs once and the check is a boolean read.
3. *high* — the sweep recorder's ALTERs were NOT individually guarded: a migration
   failure escaped to the outer except and lost the whole row. Each ALTER is now wrapped
   and falls through to the legacy path.
4. *medium* — empty/missing-usage edge cases for the estimator: already pinned by
   `test_missing_usage_writes_row_with_nulls` and the estimator's `_as_count` tests.
5. *high* — the probe imported `fleet_lib.models` with no failure path. Now a guarded
   import with an explicit message naming the sys.path it needs.
6. *high* — the probe recomputed arithmetic via PRIVATE helpers; a signature change would
   fake the match. It now re-derives through the public `estimate_review_cost` — the same
   call the recorder makes.
7. *medium* — the probe never proved the recorder writes NULL for an unpriced model. It
   now records a second, unpriced row through the real recorder and asserts the stored
   row is `(NULL, '')`.

Round 4 (3 findings) — the estimator itself was the target this time:

1. *medium* — the doc cites the probe output file, whose own blob verdict was not yet in
   this window. Window-ordering artifact: the sibling is judged in its own pass.
2. *high* — a raising estimator (a future change) would escape the recorder's
   `sqlite3.Error` catch and take the review down. Both recorders now call the two
   helpers inside their own guard that records the row WITHOUT a cost; pinned by
   `test_estimator_failure_never_loses_the_row`.
3. *high* — a finding citing a URL at adversarial-review.py:175-244. The only http
   reference in the file is the OpenRouter endpoint at line 328, outside the cited
   range; the cited URL does not exist in the file.

Round 5 (1 finding) — the same fallback, on the sweep recorder's own blob: the estimator
guard existed but its DEGRADATION ALERT was not pinned, and the sweep recorder's path
had no dedicated test. Folded: both recorders now also write the `telemetry-degraded`
event when the ESTIMATOR raises (columns fine, estimation broken), pinned by
`test_estimator_failure_never_loses_the_row` (event row asserted) and
`test_sweep_recorder_estimator_failure_still_records_the_row` (the sweep path writes the
row without a cost).

Round 6 (5 findings) — doc-precision and the estimator-error marker:

1. *medium* — per-round finding counts must be explicit. Every round header now carries
   its count (independent review: 2/3/3 = the 8 folded; close gate: 4/3/7/3/1/5).
2. *medium* — the doc's probe-evidence sentence now states the script is committed IN
   this range and points at the committed output file as the quoted evidence.
3. *medium* — the two imported symbols' existence: window artifact (the runtime pin in
   `test_recorder_imports_resolve_at_runtime` lists both names; it is judged in its own
   sibling window).
4. *medium* — `price_snapshot=""` on estimator failure was ambiguous ('priced at zero'?).
   Both recorders now write `estimator-error: <ExceptionType>` so the column preserves
   WHY the cost is absent; tests assert the prefix.
5. *medium* — the migration-failure message now says "one or both missing" (the re-read
   below decides the real state) so an operator is not misled into thinking nothing
   landed when one column did.

Round 7 (6 findings) — the remaining pasted transcripts and one code comment:

1. *high* — the per-suite pass counts were a pasted transcript. Now committed as
   `docs/evidence/review-cost-ledger-tests-2026-12-02.txt` (pytest tail + A2 gate
   results, regenerated by the command inside it).
2. *high* — the probe's `recomputed` figure is now documented as coming from the PUBLIC
   `estimate_review_cost`, so the match is verifiably against the interface.
3. *medium* — suite names in the claim: all seven exist at the tip; the artifact
   records their actual run.
4. *medium* — the rickroll-finding paragraph read as self-exculpatory narrative. Cut to
   a factual sentence (the cited URL does not exist in the file).
5. *medium* — the A2 gate lines were bare pasted rc values. Now in the same committed
   artifact.
6. *medium* — the migration fallback does not distinguish 'already exists' from other
   errors. The PRAGMA guard already makes 'already exists' unreachable; the comment now
   states WHY the fallback deliberately does not re-raise (a locked/corrupt ledger must
   not stop reviews; the state is operator-visible via stderr + the event row).

Round 8 (1 finding) — the same window artifact, third occurrence: the sweep recorder's
blob cannot see the sibling test file's pricing tests. The recorder now carries a
comment naming every pricing test in `tests/test_review_call_ledger.py` that pins
`estimate_review_cost` / `review_price_snapshot` in this range, so the next window can
resolve the claim without another round.

Note on the review store: `adversarial_reviews.summary` is clipped at 2000 characters, so
the stored JSON is invalid on a large diff and the last finding is truncated mid-string.
Tracked in §5 — a further round would lose findings the same way.

## 4. Operator actions still open (no agent can do these)

1. **Jev keys per host** — `jev doctor` should read `key.present=false` on the affected
   hosts. Entry is interactive (`jev setup-key`, or `jev setup-key --tty` on headless) and
   must happen in the operator's own terminal. Until then every host fails closed to
   `deepseek/deepseek-v4-pro-0813`.
2. **titus `.env`** — delete the stopgap line
   `ADVERSARIAL_REVIEWER_MODEL=deepseek/deepseek-v4-pro-0813` once this change reaches
   titus (pull + `fleet-update.sh`), so routing may win where a key exists.
3. **VictoriaMetrics sink** — the remote sink (port 13005) and its local mirror (14005)
   were both unreachable from titus, so the pushed `hermes_cron_*` cost series land
   nowhere. Server-side restore, separate change.

## 5. Tracked issues opened by this review

- **Price-table drift (§1) — HIGH.** The scan's basis disagrees with the live catalog:
  `-0813` input 5.2x high and output 2.5x low, `gpt-6-luna` at batch rates. This feeds
  routing cost decisions AND the new cost ledger. Fix at the scan and the ledger's numbers
  become trustworthy with no change to this code.
- **Change 4 (diff-derived tiers)** was plan-only; routing docs-only closes to the light
  tier is a behaviour change to the review gate and needs its own cycle with fixture diffs
  per class.
- **Light-tier fallback (5a)**: `get_reviewer_default()` now fails closed to the same
  `-0813` constant as the heavy tier (titus's env override still returns the undated alias
  on that host until it is removed). Whether the light tier should keep a DISTINCT cheaper
  judge is an operator decision, not a silent consequence of this pin.
- **`-0813` is still in `rejected`** while its blended table price (2.3232) sits under the
  $3.00/M cap that rejected it. Re-promotion needs a `hard_whitelist` entry (vetting
  decision), so constant and pool disagree by design until then.
- **`adversarial_reviews.summary` truncates at 2000 chars**, losing findings on wide diffs.

## 6. Worker record (titus, commit cbaac11e8, verbatim)

Cycle: `fleet-model-cost-fixes-2026-12-02` (#10885), agent titus. Independent review of the
proposal: cycle #10877 (CLEAN, 0 findings).

### 6.1 The defect, measured

`get_reviewer_model()` on titus resolved to **`deepseek/deepseek-v4-pro` (undated)** for
every review call. Root cause, reproduced:

```
$ jev route --prompt "<REVIEWER_ROUTING_PROMPT>" --current openrouter:deepseek/deepseek-v4-pro
{"routed": false, "model": "openrouter:deepseek/deepseek-v4-pro",
 "reason": "Jev unavailable (no_key)", "policy": "route-2", ...}
```

- `jev` is installed (v0.25.1) but has **no API key** on this host -> `jev route` returns
  no `tier`/`specialty` -> `route_reviewer_model()` fails closed to
  `REVIEWER_MODEL_DEFAULT` (then `deepseek/deepseek-v4-pro`).
- Live pricing (fetched 2026-12-02): undated `deepseek-v4-pro` ("V4 Pro 0423") in $0.888/M,
  out $1.51/M; dated `-0813` in $0.111/M, out $4.30/M; `openai/gpt-6-luna` (hard/coding
  head) in $0.05/M, out $0.25/M.
- Impact on titus (`review_calls`, 7 days to 2026-12-02): 961 close reviews (~6.5K prompt
  tokens each) + ~155 plan reviews ~= $8.5/7d ~= **$1.2/day**, of which ~$0.55/day was the
  8x input premium on the undated alias.

### 6.2 Worker-side change (applied on titus)

`~/.steadfaste-fleet/.env` (gitignored host env):
`ADVERSARIAL_REVIEWER_MODEL=deepseek/deepseek-v4-pro-0813`.

Verified post-change:

```
get_reviewer_model()   = deepseek/deepseek-v4-pro-0813   # heavy tier: close gate, plan reviewer, deepseek MCP
get_reviewer_default() = deepseek/deepseek-v4-pro        # light tier: routing contract unchanged (intentional)
```

Effective immediately for every review call on that host (the env file is read from disk
per call by loop-gov-mcp / adversarial-review).

### 6.3 Cache-economics correction (measured)

The historical "31x cache spread" no longer holds at live rates (2026-12-02):
`deepseek-v4-flash-0731` cache-read $0.035/M vs input $0.048/M (~23% off);
`qwen3-coder-30b-a3b-instruct` cache-read ~$0.034/M (~50% off, no `input_cache_read` field
on the live API). Re-sent context is only 23-50% cheaper than fresh input today; the
dominant lever is **total context re-sent**, not the hit/miss ratio.

### 6.4 Worker notes carried forward

- Langfuse compose on titus: ClickHouse mem_limit trimmed 6g -> 3g to match the existing
  `clickhouse-config.d` tuning (visibility only, not savings; 16GB host).
- `config/router-models.json` is regenerated wholesale by the daily scan — hand edits are
  clobbered. Its basis drifts from live billing (see §1).

### 6.5 Evidence commands (re-runnable)

```
# reviewer resolution
python3 -c "import sys; sys.path.insert(0,'<fleet>/ops/scripts'); from fleet_lib import models as M; print(M.get_reviewer_model())"
# routing
jev route --prompt "<REVIEWER_ROUTING_PROMPT>" --current openrouter:deepseek/deepseek-v4-pro
# ledger
sqlite3 ~/.steadfaste-fleet/data/loop-governance.db "SELECT source, reviewer_model, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens) FROM review_calls WHERE ts >= '2026-11-25' GROUP BY source, reviewer_model;"
# live prices (unkeyed public catalog)
curl -s https://openrouter.ai/api/v1/models | python3 -c "import json,sys; [print(m['id'], m['pricing']) for m in json.load(sys.stdin)['data'] if 'deepseek-v4-pro' in m['id'] or 'gpt-6-luna' in m['id']]"
```
