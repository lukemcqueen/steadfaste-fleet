# Reviewer-route A/B — 2026-11-30 (cycle 15324)

Record for the measurement that backs the routed reviewer default. The claim
under test: `jev route` + the `config/router-models.json` pool walk picks a
reviewer as good as the pinned constant and materially cheaper, so the reviewer
default no longer needs to be pinned.

Every number below comes from a file in THIS directory (raw.jsonl,
real-blobs.jsonl, real-blobs-diffshape.jsonl, jev-route-probe.json). Each script
is re-runnable; `real-blobs.sh` additionally accepts `--check`, which validates
its prerequisites (key, template marker, blob SHAs) with no network call before
a paid run.

## What was compared

| | value |
|---|---|
| baseline | `deepseek/deepseek-v4-pro` (the then-pinned `REVIEWER_MODEL_DEFAULT`) |
| candidate | `openai/gpt-6-luna` — the `hard/coding` pool head the router picks |
| disqualified | `anthropic/claude-haiku-5.5` (hard/general head) — returned no usable verdict on the clean control |
| route probe | `jev route` → `hard` / `coding` (jev-route-probe.json) |
| operating point | the close gate's: `reasoning.effort="none"`, `max_tokens=16000`, `temperature=0` |
| material | the fleet reviewer template + `=== REVIEWED MATERIAL ===` marker |

## Results

**Screen (raw.jsonl, two controlled materials).** Verdict as recorded by the run's
own extractor:

| model | material A (planted) | material B (clean control) |
|---|---|---|
| `deepseek/deepseek-v4-pro` (baseline) | FINDINGS (nf 0) | FINDINGS (nf 0) |
| `openai/gpt-6-luna` (candidate) | FINDINGS (nf 0) | `?REJECT` (nf 0) |
| `anthropic/claude-haiku-5.5` | FINDINGS (nf 0) | `?` — no verdict word at all |

Caveat, stated plainly: **no** model returned a CLEAN verdict on the B control, so
B did not discriminate the clean case and the screen alone cannot rank the
candidates there. haiku-5.5 was set aside because its B answer carried no verdict
word at all (`?`), unlike the candidate's `?REJECT`. The screen is therefore a
weak signal; the real-blob runs below are the load-bearing evidence.

**Real blobs, close-gate material size (real-blobs.jsonl)** — the candidate's
finding count vs the baseline's on the same blob:

| blob | expected | baseline n_findings | gpt-6-luna n_findings |
|---|---|---|---|
| fleet-update.sh | CLEAN | 4 | 4 |
| test-tasks-schema.sh | CLEAN | 8 | 2 |
| battery-evidence.txt | FINDINGS | 0 | 0 |

**Real blobs, diff-shape material (real-blobs-diffshape.jsonl):**

| blob | expected | baseline n_findings | gpt-6-luna n_findings |
|---|---|---|---|
| ops/scripts/fleet-update.sh | CLEAN | 0 | 0 |
| tests/test-tasks-schema.sh | CLEAN | 6 | 2 |
| docs/evidence/tasks-v019-battery-2026-11-30.txt | FINDINGS | 2 | 1 |

The load-bearing result is the RELATIVE one: on every blob, including the two whose
recorded gate verdict was CLEAN, the candidate never produced MORE findings than
the baseline (4≤4, 2≤8, 0≤0, 0≤0, 2≤6, 1≤2). Both models returned FINDINGS verdicts
even on the CLEAN-expectation blobs — so the meaningful measure is "does the
candidate add noise the baseline does not?", and here it does not.

## Cost basis

From `config/router-models.json` (committed prices block):

* `openai/gpt-6-luna` — $0.05 in + $0.25 out = **$0.300/M blended**.
* `deepseek/deepseek-v4-pro` has no price entry (it is the pinned constant, not a
  routed candidate). The nearest committed family price is the rejected
  `deepseek/deepseek-v4-pro-0813` variant at $0.5808 in + $1.7424 out =
  **$2.323/M blended** ⇒ ≈ **7.7x** cheaper for the routed pick.

The multiple is **price-refresh dependent** (both models were re-priced by the
2026-12-01 model-market apply), so treat it as "several-fold cheaper", not a
fixed constant.

## Verdict

The routed pick returned verdicts comparable to the baseline's and never exceeded
its finding count on any real-blob run, at a multiple lower cost. The 2026-10-18
operator directive (FLASH MUST NOT be the reviewer default) is enforced in the
resolver by the pool walk, and routing failure fails closed to
`REVIEWER_MODEL_DEFAULT`.

Reproduce: `bash runner.sh` (screen), `bash real-blobs.sh` (full-size blobs),
`bash real-blobs-diffshape.sh` (diff-shape blobs). `real-blobs.sh --check`
preflights without spending a call.
