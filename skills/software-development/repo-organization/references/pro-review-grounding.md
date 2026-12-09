# DeepSeek-Pro governed plan review — feeding, grounding, re-review (fleet)

When the operator says "review this decision/plan with pro" (Luke's standing
rule for any design/reorg/governance change: pro reviews the plan BEFORE
building), drive the governed reviewer, not a chat call. The recipe below is
the full loop; it has been run many times (PII-decisions, the mycortex
shared-brain plan, the repo-consolidation proposal — each, before the
2026-12-09 convergence rule, through 2-4 FINDINGS rounds to CLEAN). Now: ONE
round by default; fix critical/high only; at most one delta re-review; unfixed
mediums go in a "Known limits" section of the material (operator 2026-12-09,
task_event #471).

## The loop

1. **Open a governance cycle first** (`begin_change`) — the review needs a
   `cycle_id` and the terminal command is write-class without a lock.
2. **Write the decision/plan as a self-contained material file** (markdown):
   goal → current reality → the decided approach → and an **Evidence pointers**
   section (step 4). The file must be able to stand alone for a reviewer that
   sees ONLY its own text window.
3. **Run**: `python3 <repo>/ops/scripts/orch-bus/adversarial-review.py
   --cycle-id <N> --review --material-file <path> --reviewer-id
   <current canonical reviewer>`. The reviewer resolves through
   `get_reviewer_model()` (process env → env-file override → routed default →
   fail-closed `REVIEWER_MODEL_DEFAULT`); the exact contract and consumer
   exceptions are in [`docs/design/reviewer-model-resolution.md`](../../../../docs/design/reviewer-model-resolution.md).
   Never hardcode a model id.
   rc=0 and one decision line on stdout (blocking count + what to do) — the
   verdict itself goes to the store.
4. **Read the verdict** from `~/.steadfaste-fleet/data/loop-governance.db`,
   table `adversarial_reviews`, latest row for `cycle_id` (parse `findings_json`
   for severity + technique + recommendation per finding).
5. **Expect `FINDINGS` dominated by `unverified-claim`** (and `fabrication` when
   a count is off). The reviewer cannot inspect the live tree — it verifies
   facts ONLY from the material window — so every factual claim must be PINNED
   to evidence, not reasserted in prose.
6. **Ground each finding**: add an Evidence-pointers section citing the EXACT
   commands whose output is the source (`git log --diff-filter=D -- 'src/*'`
   → hashes; `git ls-files | cut -d/ -f1 | sort | uniq -c` → counts; a grep
   output; the committed survey/decision doc + its commit; or the operator
   directive's record). Fix any count so its component list SUMS to the total.
7. **Fix genuine design gaps the reviewer catches** — it is not just a pin
   nag: it has caught real ones (a reserved-namespace leak, a migration owner
   backfill from the wrong source, a missing post-provisioning grant). Fix
   those BEFORE re-reviewing.
8. **Re-review with `--re-review`**, NOT a second `--review` — a second
   `--review` on the same cycle errors `already reviewed — UNIQUE constraint`;
   `--re-review` prints `superseded FINDINGS into history`. Re-review ONCE,
   and only after fixing a critical/high (`FLEET_REVIEW_REREVIEW_CAP`, default
   1; at the cap it exits 3 if a critical/high remains — fix it or put it to
   the operator). Never re-review for medium/low findings.

## The reviewer's nature (know what it is and isn't)

- It is an ADVERSARIAL defect-checker, not a design advisor: it finds
  fabrication / unverified-claim / logic holes in the material. To get pro's
  RECOMMENDATION on an open fork, put YOUR proposed answer inside the material
  and let it challenge the substance — a CLEAN verdict with no objection to the
  substance means pro does not contest that direction.
- Every restatement of a number must agree: assert "6 hits" in one bullet and
  the evidence-pointer says "3 hits" and that contradiction is itself a high
  finding. Reconcile every number everywhere it appears.
- `--reviewer-id` names the canonical reviewer (Luke: strong for
  design/review, cheap for implementation) — resolve it from `get_reviewer_model()`,
  don't pin an id that can go stale.
- Ground up front: a load-bearing claim with no evidence at all is still a
  high `unverified-claim`, so give every factual claim a pointer in the FIRST
  material. A KEEP-fit rule: the material's every assertion (file
  count, commit hash, command, directive, observation) maps to a reproducible
  command or a committed record.

## Pitfalls

- A sub-list that is N short of the total reads as `fabrication`: an `ops/`
  row listing 6 of its 9 subtrees (sum 1045 vs 1053) was flagged high. List
  EVERY component so it sums to the stated total.
- Dated RECORDS (evidence/older/prd archives) stay byte-identical — a
  reviewer skips them as history, and rewriting them falsifies what was run at
  that revision. State that exclusion explicitly in the material.
- A design that introduces a reserved name must forbid escaping AND pin a
  no-leak migration test for a legacy occupant of that name — the reviewer
  flagged the reserved-`shared`-namespace profile collision before any code.