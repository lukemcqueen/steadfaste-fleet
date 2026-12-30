---
name: verify-and-ship
version: 0.1.0
category: software-development
description: >-
  Pre-ship verification: the mandatory change checklist and the eight-question
  self-critique before end_change() or delivery (absorbed change-checklist +
  reflexion-check). Load before ANY delivery or close.
pinned: true
aliases:
  - change-checklist
  - reflexion-check
related_skills:
  - task-orient
  - execute-right
  - loop-governance
  - governance-closeout
---
<!-- Backport provenance (deployed -> repo): the DEPLOYED copy of this file carried
     lessons the repo lacked. Every repo-only line it would drop was checked by phrase
     match and is a reflow or a deliberate CORRECTION, so the direction is
     deployed -> repo. Everything below is the deployed lesson copied verbatim, plus this
     note; it was NOT authored in the backport range that landed it. -->

# Verify and Ship — Pre-Delivery Validation

The easy path (one file, one test) is never the complete path. Ask: what else
does this touch? Did the SYMPTOM resolve? Did I check siblings? Did I run the
doctor? Did I push so the fleet benefits? Run the self-critique BEFORE
delivering anything; run the checklist before any end_change().

## ⚡ MANDATORY GATE — independent review before user submission

**Moderately complex changes MUST get an independent gap/improvement review
BEFORE the solution is submitted to the user.** This is a gate, not advice —
it exists because the author's own self-audit (the reflexion below) is exactly
the judgment that overclaiming slips past, and it is why Luke put this in the
always-loaded skill.

**What makes a change "moderately complex" (any one of):**
- touches more than one file, or more than one subsystem, or a shared/upstream
  surface;
- changes behaviour an OPERATOR relies on (deploy, config, cron, gateway,
  enforcement, governance, security, backup/restore);
- carries a load-bearing claim to the user ("fixed", "verified", "deployed",
  "cleaned up", "works") beyond a single trivial command;
- any error would cost the user materially (data, availability, trust).

A genuinely trivial change — one file, no operator-facing behaviour, no
load-bearing claim — is exempt. When in doubt, SKIP the review (operator
2026-12-09, task_event #471).

**Run the gate BEFORE presenting the solution to the user:**
1. Get an INDEPENDENT second read — not your own second pass. In order:
   (a) the open-cycle adversarial review —
   `ops/scripts/orch-bus/adversarial-review.py --cycle-id <id> --review`;
   (b) a delegated fresh-session reviewer via `delegate_task` with an
   adversarial brief ("You did NOT do this work; find real gaps and errors,
   not praise; flag any claim you cannot verify as UNVERIFIED"); (c) a peer
   agent. Never a self-review by the author — that is the reflexion, and it is
   NOT this gate.
2. Give the reviewer the CHANGE material (plan, diff, or the claim being
   delivered) AND, where the claim is behaviour, the session tool log / the
   evidence refs that would substantiate it — so it judges substantiation, not
   internal consistency.
3. Fix every critical/high finding BEFORE submitting (at most one delta
   `--re-review`, only if a critical/high was fixed); document each medium you
   do not fix as a Known limit; fold low/info only if trivial. A review that
   returns only praise was not adversarial — do not treat it as clearance.
4. Show the review to the user when you submit:
   `↗ Reviewed independently for gaps (N blocking fixed, M medium documented)` — or, if a
   true independent read was not possible (no peer, no reviewer, structural
   bar), say so and mark the gap:
   `↗ Independent review NOT possible — own-work only, treat claims as UNVERIFIED`.

**Read the verdict back from the STORE — the runner prints nothing on its success path, and an
EMPTY reply can still record a verdict.** Both look like a review from the command's output, so
the DB is the only place to settle it:
- `adversarial_reviews` carries ONE current row per cycle (`cycle_id, reviewer_id,
  reviewer_model, verdict, findings_json, summary`), with superseded rows in
  `adversarial_reviews_history`; `review_calls` records `prompt_tokens / completion_tokens /
  `reasoning_tokens` per call. Query both. Never report "no review ran" — or "CLEAN" — from stdout.
  The store is sqlite at `~/.steadfaste-fleet/data/loop-governance.db` (LOOP_DB in loop-gov-mcp.py;
  the `state/*.db` files are 0-byte placeholders, not the DB). It is PER-HOST: a peer's PENDING
  cycle id lives on the peer's host DB and cannot be closed from yours — message the peer to close it.
- **The row's `verdict` column reads `FINDINGS` whenever ANY finding exists — including info-only
  findings whose JSON verdict is `CLEAN`.** So take the verdict AND the severities from the JSON you
  parse out of `summary`; the column alone cannot tell you whether you are blocked. A finding whose
  own `recommendation` says it is a property of the reviewer's window (the window cannot see the
  diff, the sibling `docs/evidence/` file, or git history) is non-blocking — fix the change, not the
  window, fold it if a cheap fold exists, and do NOT re-roll the reviewer over it.
  **A finding that states a FACT you can disprove is answered the same way — a hallucinated
  typo in a hash, a write the code does not perform.** Verify it with a command FIRST (the
  hash resolves, the function returns None for that input), then turn the claim into an
  in-artifact check — resolve the value at runtime and exit non-zero when it does not, add the
  test that pins the behaviour — rather than re-wording prose, which re-files on the next pass.
- **`completion_tokens` equal to the caller's `max_tokens`, with the content empty, means the
  reviewer reasoned to the cap and answered NOTHING** — yet a verdict may still be recorded from
  that empty reply, which is not a review. The signature is in `review_calls` (reasoning tokens at
  or near the cap). Re-run the same invocation with the reasoning effort turned down for that call
  (`REVIEWER_PLAN_REASONING_EFFORT=none`); the same material then completes in a few hundred
  tokens. Material SIZE is not the lever for THIS shape — a 6 KB prompt burns the cap exactly like
  a 60 KB one — so do not shrink the material to work around it. Disclose the override in the
  material AND in the close note: it is still an independent read, and the operator needs to know
  which knob was turned.
- **A DIFFERENT shape records NO ROW AT ALL: the runner CRASHES on the empty reply** —
  `AttributeError: 'NoneType' object has no attribute 'find'` out of the review-JSON extractor,
  non-zero exit, and the cycle carries no verdict. The store query is what tells the two apart: one
  has a row, this one has none, and stdout looks like a review in neither case. Do not loop the
  invocation — **SPLIT the material**: run the recorded gate on the NOTE-ONLY material (change
  summary, constraints, rejected options, verification) and hand the DIFF-carrying material to a
  delegated fresh-session reviewer. The recorded row then exists AND the substance gets an
  independent read from the party that can see the diff. Say in the close note which half each
  reviewer saw, so nobody reads a note-only verdict as a review of the code.
- **Brief the delegate as NUMBERED FALSIFICATION TARGETS, and expect "could not verify" on live
  claims.** "Review this" returns praise; name the material file by PATH (never a paste), attach the
  range's diff, then list what to attack — "1. construct a case where this reports clean while the
  defect is live; 2. read every branch and say whether any degrades to a silent pass; 3. are these
  tests discriminating, or would any pass against a broken implementation; 4. does any claim exceed
  what its cited command shows" — and ask it to name any test that CANNOT fail. A subagent holds no
  governance lock, so it cannot execute anything: every live-execution claim you want judged must
  carry the command that re-produces it, or you will collect `info: could not verify` for each one.
- **`--re-review` SUPERSEDES the current verdict**, so a diagnostic re-run replaces a good review
  with whatever the new reply contained. Do not experiment on a cycle holding a real verdict; and
  when you do re-review, the material must be a full rewrite of the FINAL state (see the folding
  rule above) — never a folding note appended under the old description.
- **A CLEAN verdict whose own summary says it could not see the DIFF is not clearance.** The window
  holds only the material you passed, and the summary frequently names what fell outside it ("I
  could not check the actual diffs of the N listed files … those belong to their own
  blobs/windows"). A note-only material therefore returns CLEAN *because* it was blind, not because
  the code is sound — the same self-report that makes the finding non-blocking makes the verdict
  non-authorising. Rebuild the material with the ACTUAL diffs embedded (production files, tests,
  and every doc block the reviewer must verify) — in the FIRST material, since a cycle gets one
  `--re-review` (`FLEET_REVIEW_REREVIEW_CAP`, operator 2026-12-09, task_event #471); a
  diff-carrying pass finds defects a prose pass structurally cannot.

**Two hard rules:**
- An independent review MUST happen before the solution reaches the user. If
  you are one tool call from submitting with no review done, stop and get one.
- A review the AUTHOR writes is not the gate. Either it is genuinely
  independent (fresh session / peer / established reviewer), or the submission
  carries the `↗ Independent review NOT possible` marker and its load-bearing
  claims are labeled UNVERIFIED. There is no middle state.

## The nine reflexion questions (before you commit or push)

1. **Did I complete everything the user asked?** Re-read the original request,
   including implicit items. If NO: finish before delivering.
2. **Did I verify every claim with real tool output?** "It should work" is not
   verification; "curl returned 200" is. A claim that a suite passes is a claim
   about a RUN — commit the run. A claim about a guard is verified AT the
   guard, never inferred from the caller. Name the BUILD, not just the run (a
   demo of `target/release/<bin>` measures the last build, not the source).
   A runner missing here is solved by installing it into an isolated venv, not
   by softening the claim; only if it genuinely cannot run HERE, verify the
   substance another way and LABEL which route you used. Cite evidence the
   reader can REACH (a path they can open).
3. **Did I follow governance for every change?** Every file created/modified:
   begin_change → work → end_change(…, scores), scored, no orphans. If
   NO: score the missing cycle or confess the gap.
4. **Did I handle all edge cases and failure paths?** Error path, empty state,
   malformed input, sibling call sites. Probe the GATE itself: point the
   checker at input it must reject and show it failing non-zero. A failure is
   only a finding once you know the check RAN (run it with the runner it was
   written for). Probe the PROBE: when a check fails, verify its own
   assumptions before blaming the artifact.
5. **Anything I would do differently?** Document it; if recurring, save as a
   lesson.
6. **Irony check:** does my execution contradict my change? (shipping a
   "be thorough" rule without running the verifier on it). If so: undo the
   bypass, do the rule, then ship.
7. **Anti-sycophancy** (AGENTS.md "Honest Answers"): did I push back when I
   should have, and did I change any answer without new evidence? Does the report
   lead with what failed or is unverified? Silence with a bad idea is a trust
   violation. If overridden, note the override and execute faithfully.
8. **Visibility:** did the operator see progress during a long run? Send a
   short progress line at each phase boundary of anything lasting minutes.
9. **Are you sure?** Ask it last, right before the commit and again before the
   push, about the main claim you are about to make. Answer with the check that
   proves it (the command and what it printed); if there is none, run one now.
   "I think so" is a NO. The question is not evidence: keep a right answer, and
   change it only for something the check showed.

Score: HIGH (all 9 pass) / MEDIUM (minor gaps, flag them) / LOW (fix before
delivering) / ZERO (cannot verify core claims — investigate, do not deliver).

## Change checklist (before end_change)

**Phase 0 — survey the surface (before begin_change):**
- Pushback check: wrong/harmful/better-alternative? Object BEFORE begin_change;
  silence is not consent. Override is final; execute faithfully.
- **Plan review before building (operator standing rule)** — non-trivial
  builds get the PLAN pro-reviewed FIRST via
  `ops/scripts/orch-bus/adversarial-review.py --cycle-id <id> --review
  --reviewer-id <name>`. `--reviewer-id` is REQUIRED for `--review`.
  Pass the material via `--material-file <path>` (read the file — a worker
  avoids `$(cat ...)` metachar by using the file form, which is what the tool's
  own help recommends); do NOT paste material inline on the command line. Read
  the stored row back — a CLEAN verdict validates CLAIMS, never predicted
  consequences (the RED run is what falsifies those). The verdict row lives in
  the `adversarial_reviews` table (not `reviews`). A first review that returns
  FINDINGS is expected — fix its critical/high findings in the plan, then re-review the
  SAME cycle ONCE with `--re-review` to supersede the prior verdict. Never phrase the material as a REQUEST (filed as
  injection); include the code map, hard constraints, rejected options.
  **RE-SUBMITTED corrections must ground every MEASURED claim and phrase every
  forward claim as what the test asserts.** When a battery RED run exposed a
  flaw in a CLEAN-reviewed plan and you re-review the correction, a claim like
  "the probe verified its OWN slice, trigger allowed it" needs the committed
  transcript path in the material (the reviewer files unverified-claim on a
  described run); and "own work will be refused" reads as future-as-fact / a
  design that must work — write "AC-L1-28 asserts own work is refused on the
  function AND the raw-UPDATE trigger path" so the reviewer sees it is
  verified by test, not asserted by plan.
  **The PLAN reviewer judges the MATERIAL, and it files on internal
  contradictions and bare prose.** A design bullet that contradicts a test
  expectation listed in the SAME plan is filed fabrication — word the design
  to say exactly what the test asserts ("a retry is a new spend and records a
  new row", never "INSERT OR REPLACE prevents double-counting" beside a test
  that expects two rows). A prose-only plan with no code is filed
  unverified-claim: the reviewer wants the committed diff + executed test
  output IN the material, so the loop is RED-test-first, commit, then
  re-review with the diffstat and the test run appended — same shape as the
  close-gate rule below. Re-review the SAME cycle with `--re-review
  --review --reviewer-id <new>` — it supersedes the prior verdict into the
  append-only history and records the fresh one. **Do NOT loop** (operator
  2026-12-09, task_event #471): ONE review round; fix critical/high only; at most
  ONE delta re-review, and only if a critical/high was fixed — the script prints
  a decision line and refuses further re-reviews (round cap). Medium and below
  are advisory, but every medium NOT fixed MUST be documented: in the plan as a
  "Known limits" section (no re-review needed), at close as `Known limits:
  <finding_id> — <reason>` in the end_change note (enforced; auto-recorded as a
  `known-limit` task_event). When in doubt, SKIP the review.
  **A re-review after FOLDING findings must be a FULL REWRITE of the material to
  the final state — never a "folding" note appended under the old description.**
  The reviewer's window cannot see the repository: it judges only the material
  you hand it. If the upper section still describes the pre-fix code (the old
  commit ref, the removed heuristic) while a folding paragraph below says the
  code changed, the reviewer reads the stale upper text as the current state and
  files the contradiction as FABRICATION — costing you a round re-reviewing your
  own inconsistency, not the code. Rewrite so ONE commit ref and ONE code
  description appear anywhere; embed the ACTUAL committed file verbatim for the
  lines the reviewer must verify (the constants a guard imports, the filter logic);
  let the folding note state only what changed and why.
  **Enumerate EVERY edit the range contains in the material's change list —
  prose, doc and evidence edits included.** The window sees only the material,
  so a fix you genuinely made but never listed reads as scope-drift ("the write
  is described but absent from the change"), and that finding costs a round the
  diff had already answered. When a finding's remedy is deliberately DEFERRED,
  say so AND record it as a tracked issue in the cycle (`record_issue`) — an
  unrecorded deferral reads as a dropped finding, while a recorded one shows the
  reviewer the deferral is governed.
- Name the cycle for the diff it will CONTAIN, not the instruction that started
  it; sized so the close review can read it (blob count, not line count).
- grep the repo for the old name/term; check cron jobs.json; cron install
  arrays; updater register() calls; doctor expected-cron lists; deployed path.
- PII scan — `secret-leak-detector.sh` before pushing.

**Phase 1 — test the change (no simulated output):**
- Scripts run with real inputs; DOGFOOD: the deployed copy runs its real
  invocation. Syntax: .sh bash -n; .py py_compile; .yaml safe_load.
- A scripted bulk edit must ASSERT its match count, then be scanned for
  artefacts (escaping residue, duplicates, self-contradicting never-clauses).
- Run the SIBLING tests that exercise the seams you changed; prove
  pre-existence of a failure at the range base in a worktree (run both sides
  the same way, absolute paths). Two recipes: `git worktree add -q /tmp/wt-base
  <base-sha>`, run the failing test inside it, then `git worktree remove
  --force /tmp/wt-base`; or swap just the changed file back (`git show
  HEAD:<path> > <path>`, re-run, restore) — prefer the worktree when the change
  touches several files, since a single-file swap cannot prove the rest. **Once a
  failure is PROVEN pre-existing, record it as a tracked issue (`record_issue`)
  and say so in the close note** — folding an unrelated fix into your range
  misrepresents the diff, and silently ignoring it hands the next reader a red
  suite they will attribute to you. The recorded issue is what makes "not mine"
  a governed decision instead of a shrug.
- **Finish the job (operator 2026-12-17).** Work you were asked for is not done at the commit or at `end_change`: run the dogfood (`bash ~/.steadfaste-fleet/scripts/fleet-dogfood.sh --force`), the doctor, and the lone `git push` yourself and fix every issue they show; never ask the operator for permission to dogfood or push. Then, with no task left, STOP and report to the operator; do not invent more work. Still ask first for irreversible or sensitive writes nobody requested (schema migrations, credential changes, unattended destructive jobs).
- A test run that can take over a minute must report progress at least once a minute (KST line with done/total, ETA, running test); if the repo lacks it, install it per `change-test-loop` ("Silent runs are defects") and run long suites in the background with a log you point the operator at.
- Run the FULL suite WITHOUT `-x`/`--maxfail` when triage is the goal: a
  first-failure stop hides the other reds you need to separate pre-existing
  from introduced, so the report answers nothing about the rest of the change.
- **A red test can be ENV-COUPLED, not a regression: it asserts a DEFAULT while
  the live host deliberately overrides it.** A resolver test asserting the
  session model falls back to the baseline fails on a host whose `.env` sets
  `SESSION_MODEL`; a reviewer-budget test asserting effort `low` fails on a host
  whose `.env` sets `REVIEWER_REASONING_EFFORT=none`. Signature: the `expected`
  is the canonical default, the `actual` is a value the operator deliberately
  set in live config — the code is doing exactly what it should. Do NOT fix the
  code and do NOT edit the test to match the override (that would pin the
  override into the suite); classify it env-coupled, exclude it from the
  regression verdict, and record it as a tracked issue so the next reader knows
  the suite's reds are expected on this host. Also re-run a suspicious failure
  in ISOLATION before blaming your change: a test that failed in the full suite
  and passes alone was order- or flake-dependent, not broken by you.
- **A red test right after a `pull --rebase` onto a peer's parallel commit is
  often the PEER'S OLDER TEST FILE still on disk, not your regression.** When a
  peer lands a commit that also edits the tests (e.g. a guard test re-pointed to
  derive its expected value from the code while your tree still holds its
  first-pass version hardcoding the old literal), the mid-flight rebase leaves
  the stale test in place and it fails against your CORRECT code — signature: the
  assertion compares the new correct value to the old literal. Do NOT "fix" the
  code; `git fetch` + rebase onto the newest origin (which carries the peer's
  fixed test) and re-run — it goes green. Same class: a `git stash pop` after a
  rebase can conflict in a PIPELINE-MANAGED file (a generated evidence/drift
  artifact an auto-commit on origin already updated) — take the origin version
  (`git checkout HEAD -- <f>`), not your stale local copy, then drop the stash.
  **A tree still carrying someone else's uncommitted edits rebases at all only with
  `git -c rebase.autoStash=true pull --rebase`** — plain `pull --rebase` refuses on a
  dirty tree, and the skill-reconcile pipeline deliberately leaves its in-flight
  `skills/*.md` edits uncommitted, so that dirt is normal here rather than a fault.
  Autostash preserves the edits across the rewrite; then resolve the pipeline's
  GENERATED artifact to HEAD's version and leave its skill edits uncommitted — landing
  a peer's or a pipeline's in-flight work under your own name is the one outcome worse
  than a dirty tree.
- A suite a prior session reported 'still running' may be a ghost — the
  background process died with that session and the notification never comes.
  Check for a captured log artifact; if none exists, re-run into a log file
  (`pytest -q > /tmp/<name>.log 2>&1; echo EXIT=$? >> …`, backgrounded with
  notify) instead of waiting on a handle the restart invalidated.
- Changing a DEFAULT CONSTANT breaks hardcoded old literals in tests — sweep
  both shapes (fixture AND assertion), run to prove both moved.
- **A `.py` probe or verifier committed under `docs/evidence/` still trips the repo's TDD gate.**
  The gate fires on ADDED code files and has NO docs/ exemption, so a throwaway-looking
  evidence script is refused as "new production code without a test" until a test file rides in the
  SAME commit (put it under `tests/`, which the gate recognises by path). For a probe, the test that
  earns its place proves the CHECKERS DISCRIMINATE — one well-formed AND one malformed input per
  checker, plus an import-inertness assertion — not that `main()` runs: a checker whose expected
  value is wrong marks every candidate identically wrong and reads as a model/artifact defect when
  the bug is the probe. The gate keys on ADDED files only, so a later modified-file or doc-only
  commit does not re-trigger it.
- **An assertion that something is EMPTY must compare to the empty value.**
  `assert fn()` is always FALSE when the case under test is "nothing reported",
  so the test calls itself "silent" while passing exactly when the code is
  WRONG — it only ever goes green on a false positive. Write
  `assert fn() == []`, and treat a test named for silence whose body asserts
  truthiness as an inverted assertion, not a passing test.
- **A regression test whose failing mechanism you SIMULATE needs an
  anti-vacuity sibling.** When the test must fabricate the condition it protects
  against (a hostile `sys.path`, a stub module, an injected env var, a poisoned
  config), nothing yet proves the fabrication CREATES the condition — a green
  then means the simulation was inert. Add one sibling test asserting the stub
  really does reproduce the failure, so the pair shows the fix is load-bearing.
  This is Phase 1.5's "assert the baseline reproduces the defect" applied to a
  unit test, and it is the difference between a regression test and a decoration.
  The same shape applies to a test asserting something is **SKIPPED or DROPPED**:
  it goes just as green against an implementation that skips EVERYTHING, so it
  cannot fail for the reason its name gives. Pair it with a sibling that asserts
  the skip-trigger is real — the vanished path genuinely raises, the malformed
  input genuinely fails to parse. The same shape covers an **absence of a side
  effect**: "the exempt path did not call the predicate" is satisfied by a
  counter that never moves for ANYTHING, so assert a POSITIVE CONTROL first — an
  ordinary governed call DOES move it — and only then require the count
  UNCHANGED for the exempt case. An independent reviewer files the unpinned
  version as "vacuously true", and it is right.
- **A spec field ACCEPTED by validation is not WIRED.** Adding a key to an
  allowed-keys set of a dataclass with an EXPLICIT from_dict-style constructor
  passes every acceptance test while the value is silently dropped — the
  constructor call must also pass it, and only a behavioral test that drives
  the field's effect (the RED run) catches the drop. Assert the VALUE
  round-trips (acceptance AND behavior), never just that the key is accepted.
- **A test that guards a whole-interpreter condition must run in a SUBPROCESS.**
  Once `sys.modules` holds a module, an in-process test of import/loader
  behaviour passes on the already-correct module and proves nothing; run the
  import in a child interpreter whose FIRST action is the hostile setup.
- **Exercise a NEW check on the DEPLOYED path before claiming it works,** and
  treat its own "COULD NOT VERIFY" output as a bug report about the check. A
  check written against the repo layout can be structurally unable to run where
  it ships — a module it imports that the deploy never copies, a path derived
  from `__file__` depth that resolves differently. A fail-closed check announces
  this instead of passing, which is the only reason the defect is findable; the
  fix belongs in the check, never in the message.
- **A status-reporting check must keep "nothing there" apart from "something there that cannot
  be judged."** `SKIP` ("no process to compare") and `COULD NOT VERIFY` ("a process IS running,
  but its start time cannot be read") are different facts: collapsing both into one SKIP makes the
  check MORE permissive than the deploy it mirrors, and prints a reason that is false. Give the
  present-but-unmeasurable case its own WARN naming the pid, never report the host clean while
  anything went unjudged, and test both branches separately — an independent reviewer files the
  collapsed version as a real gap, and it is right.
- **Every enumeration inside a check is a syscall that can FAIL — wrap each item so the check
  still RETURNS A VERDICT.** A check that globs a directory and then `stat()`s the results (a sort
  key, an mtime comparison, a size report) makes two passes over the filesystem, and a file removed
  in between raises `OSError` straight out of the check. The runner logs that as an ERROR, so the
  check reports **neither PASS nor WARN while the condition it guards is live** — it goes silent at
  exactly the moment the state is changing, which is the worst possible failure mode for a gate:
  whoever is acting on it sees nothing at all. Skip an unstattable item the way the check already
  skips a symlink, and add a test that removes the target between the two passes.

**Phase 1.5 — adversarial verification (mandatory, no bypass):**
- Static gate per changed script: `adversarial-verify.py --file <f> --level
  A2 --gate`; A4 for plugins/, hooks/, mcp-servers/, ops/scripts/manage/,
  fleet_doctor/, enforcer, tests. Critical/high → block. No --no-verify.
- **The enforcer ALSO demands the `adversarial-verifier` SKILL loaded in-session — running the tool alone does not count.** A commit or push naming plugins/, tests/, ops/scripts/, skills/ or hooks/ is refused with `ADVERSARIAL VERIFICATION REQUIRED` until `skill_view(name='adversarial-verifier')` lands in this session (credit is content-hashed, so a deploy that rewrote the skill clears it). Load it together with the always-skills whenever the change touches those paths, or the first push attempt is a wasted round trip.
- **The same content-hash credit gates FILE WRITES after a deploy, not just commits — a fleet-update that rewrote an always-skill (verify-and-ship itself, say) makes the next `patch` call refuse with `session skills not fully loaded` until that skill is reloaded in-session.** The block names no specific skill, so reload the always-loaded set (or the one the deploy just rewrote) and retry; do not read the refusal as a tool failure or route around it.
- Pin before/after comparisons to an immutable revision and NAME both shas in
  the artifact; assert
  the baseline reproduces the defect or the comparison proves nothing.
  **A probe that must keep working AFTER the push gets a LITERAL pinned sha, NOT
  `git merge-base origin/main HEAD`** — `origin/main` becomes the fixed revision the
  moment you push, so a range-base default then compares the change with itself and
  prints success with nothing to reveal it. Put the sha in the test as a constant
  (env-overridable for a later re-pin), say in a comment WHY it is a literal, and
  assert the materialised file really IS the pre-change copy — the identifiers the
  fix introduced are ABSENT from it and the pattern it replaced is PRESENT — so a
  baseline that silently resolves to the fixed file FAILS instead of passing
  vacuously. **Put
  that assertion INSIDE the verifier, not in prose** — read the pre-fix file
  straight out of git (`git show <base>:<path> > <tmp>/<same-basename>.py`) and
  drive the SAME probe at it, so the before-claim is re-runnable by anyone and
  the reviewer's "the RED run is not replayable" info finding is disposed by
  construction. Two traps that cost a round each: `mktemp` returns a
  SUFFIX-LESS path and loading a module from it yields empty output, so give
  the temp file the real `.py` name; and a probe FIXTURE must satisfy the
  code's PRE-EXISTING invariants or your control case measures a different
  rule (a synthetic pool head priced EQUAL to the baseline trips the
  'head not below baseline' rule and looks exactly like over-firing — fix the
  fixture, never the code). Recipe: `references/evidence-verifier-recipes.md`.
- A captured check transcript carries its EXIT CODE and WARNING COUNT.
  - **Read the exit code before reading a story into the output — `124` means `timeout` KILLED the run, so it never completed.** A probe whose visible stdout looks like a fast failure can be a process that HUNG: two runs that each printed one error line and exited 124 were hung CLIs, not rejected sessions, and the transcript was presented as probe evidence until an independent reviewer read the codes. A transcript of timeouts is evidence of an INABILITY to probe. When that happens, label the capture as an ATTEMPT inside its own recorded command (what was tried, what each exit code means, what conclusion follows), and DECLARE the gap — what is now unverified, what is claimed instead, and what would change it (a re-probe under conditions that can run) — never ship the transcript as a result. "No output" is not "failed fast"; the code is the fact. An API you could not exercise is an UNVERIFIED gap, which is a different entry from a probed absence, and the two must not share one wording.
- **A NON-SCRIPT artifact needs its real validator run NOW, not a "validated at deploy" promise.**
  For a systemd unit/template, nginx conf, or other declarative file, writing "syntax validated
  by systemd at deploy" in the material is filed unverified-claim — deploy-time validation is not
  a check THIS change performs, and the reviewer says exactly that. Run the actual validator in
  the cycle and commit the rc=0 artifact: `systemd-analyze verify <unit>` for unit files,
  `nginx -t` for nginx confs, the config's own parse command otherwise. Reproduce it AFTER the
  final edit so the artifact covers the shipped blob; `make-evidence.sh` gives the committed shape.
- Evidence scripts are READ-ONLY — never repair what they measure; never
  commit a query's output before seeing it return rows.
- A test judged by the close reviewer DERIVES expected values from the
  system's own surface (never a hand-copied constant-equals-constant echo, a
  magic bound, or a message substring).
- Commit the EVIDENCE artifact BEFORE you close — a load-bearing claim that
  lives only in the close note is filed unverified-claim and refuses the
  close. Run the checks, capture real output (command + its own rc, measured
  unpiped) into `docs/evidence/`, commit it in the SAME cycle.
  - **A claim about DEPLOYED or LIVE state needs a committed CHECK that RE-VERIFIES it, not only a snapshot that recorded it once — and that check must be able to FAIL.** A captured `is-active -> active` proves the state at capture time and nothing later, so the reviewer files the claim unverified-claim no matter how true it was; a committed assertion (`is-active` AND `is-enabled` AND the superseded artifact's count == 0) is re-runnable by any reader. The trap is that the check you leave behind after fixing a defect is often the NEXT defect: a resolver written to tolerate several spellings ("accept any of the 3 known names") cannot fail, so it silently tolerates a regression to the very name the change retired. When a change NARROWS a set of accepted values, tighten the assertion with it — assert the canonical value AND the absence of the superseded one, and prove the check discriminates by pointing it at a case it must reject. "A check that cannot fail is not a check" applies to the one you just wrote.
  - `bash ops/scripts/make-evidence.sh <out> -- <command...>` writes exactly that shape (timestamp,
    the command, its own BARE rc, sha256) and `--verify <out>` recomputes the hash, so prefer it
    to a hand-assembled log; invoke it with `bash` — it is a shell script, and a `python3`
    prefix fails with a SyntaxError on line 1; `-k` keeps the file when the command exits non-zero. Normalise this
    host's home prefix to `<HOME>` on every emitted line (`sed "s|$HOME|<HOME>|g"`) — the repo is
    public and the PII gate refuses a literal home path in a committed file. Put the whole capture
    behind a runnable verifier script whose OWN exit code is the NUMBER OF FAILED CLAIMS (never a
    trailing `echo`, which always exits 0), so `rc=0` carries information a reader can trust.
  - **In the verifier itself, CAPTURE a command's output before grepping it — `set -o pipefail` makes a
    `cmd | grep -q <expected>` claim FAIL even when grep matched.** The pipeline's status is the
    leftmost non-zero, so a command that legitimately exits non-zero (the doctor exits 1 on warnings,
    a linter exits 1 on findings) turns a passing claim red and sends you hunting a defect in the
    artifact that is not there. Assign first (`out="$(cd "$REPO" && "$PY" <cmd> 2>&1 || true)"`), then
    grep the variable; where a claim is genuinely ABOUT the exit code, assert that code explicitly
    rather than inheriting it through a pipe. This is the Q4 "probe the probe" rule at the level of
    mechanics: a failing claim is a hypothesis about your probe until you have seen it fail for the
    right reason and fixed it.
  - **Run the verifier's commands with the PROJECT's interpreter, not a bare `python3`.** A bare
    interpreter lacks the suite's dependencies, so "the tests pass" fails for a reason unrelated to the
    change. Resolve the fleet venv once at the top (`PY="${FLEET_VENV_PYTHON:-$HOME/.steadfaste-fleet/venv/bin/python}";
    [ -x "$PY" ] || PY=python3`) and use `"$PY"` everywhere.
  - **The PII gate refuses a literal home path in ANY file you write, fixtures included** — not just in
    emitted evidence lines. A test fixture holding `/home/<name>/repo` is blocked at write time, so use
    a neutral path (`/srv/example-repo`) or `Path.home()` in fixtures and generated data.
  - **Normalise the body BEFORE the hash, or repair it after.** The recorded sha256 covers
    everything except the final `sha256:` line, so a `sed` that rewrites a home prefix AFTER the
    capture leaves `--verify` failing on otherwise-correct content. Repair is three commands on
    that same file: `sed -i '$d'` (drop the stale hash line), recompute, re-append
    `sha256: <hash>`, then run `make-evidence.sh --verify <out>` and show the `OK`.
- ONE note, ONE run — every number in the close note must come from the SAME
  run as the committed artifact beside it.
- **The 'unverified-claim' reviewer loop terminates with a COMMITTED test, not
  more material.** When a re-review keeps returning unverified-claim against
  your prose even after the code fix, the reviewer is judging the MATERIAL you
  pass each round — stale or abridged material produces fresh findings on every
  pass. Stop re-writing the material: commit a hermetic test that derives its
  expectation from the artifact's OWN structure (an ordering test that greps
  for definition-before-call, a parser test asserting the full-surface count),
  run it red-and-green, and re-review citing that committed test as the proof.
  A reviewer will accept 'asserted by test X, runnable with pytest' where it
  will never accept 'verified: offsets were compared'.
- **A finding that MISREADS the code is settled with evidence, not blind
  compliance.** Reviewers file HIGHs on misreadings (a regex 'cannot match' a
  form it in fact matches, a check 'does not compare' a value it compares).
  Before changing correct code to satisfy one: run the exact probe on the real
  input, put the actual output in the re-review material, and commit a
  discriminating assertion that pins the disputed semantics (extract the real
  line and assert its token count) so the claim is re-runnable by any reader.
  Blindly 'fixing' to appease a misread degrades correct code and costs a
  round; the committed assertion ends the loop on the evidence.
- **A committed test alone is re-filed as unverified-claim unless a CAPTURED RUN ARTIFACT rides in the same range — and the ACCUSED file must itself change to point at the evidence.** Verdicts stay keyed to the blob's un-changed bytes forever, so adding a test elsewhere (or claiming it in the commit message) never clears the accused file: edit that file to reference the test, and commit `docs/evidence/<topic>-<date>.txt` carrying the exact command, output and exit code. For a script that iterates the whole environment (`env | sed` mirrors, prompt samplers), its hermetic test must CLEANSE its own test-scoped vars up front or the reviewer files an ambient-leak finding.
- **A DOC that NAMES its evidence files is still unverified-claim — the per-blob window cannot ENUMERATE the range, so INLINE the raw output rather than citing paths.** A review window that could not list the transcript a README named filed the inventory line as a contradiction, and re-filed the SAME finding after the inventory was corrected — because the blob still *depended* on files the window could not see. Naming a sibling is also how a doc asserts something its reader cannot check. Put the exact command output in the blob itself (the transcript, the score table, the exit codes) so every number is verifiable from the file being read; keep the transcript files as the re-runnable backing, never as the only place the evidence lives. Corollary: a `rereview_change` that returns CLEAN does **not** clear a per-blob finding unless the ACCUSED blob's bytes changed — a verdict is keyed to  the blob's content, so edit the named file; changing a different one leaves the verdict standing.
- **A claim YOU added to a doc without executing it is yours to REMOVE, not to re-prove.** The close
  reviewer files it unverified-claim; re-proving it spends a cycle on something the change never
  needed, and rewording invites a re-file. Deleting your own unproven sentence is the honest remedy;
  a behavior the code actually has gets the committed-test proof instead (see the env-first
  precedence case: a committed test asserting the override wins cleared it, while the doctor-WARN
  sentence — asserted, never run — was deleted).
- **The CLOSE gate is a per-blob reviewer with a limited window — pin the test's
  SUBJECT inside the test.** A test importing module internals from a file the
  close reviewer cannot see is filed FABRICATION; hardcoded expectations are
  filed unverified-claim. **The same filing hits a test that calls a helper defined
  EARLIER IN THE SAME FILE** — the window holds the CHANGED regions, not the whole blob —
  so the remedy is to make the reference DISAPPEAR rather than describe it — INLINE the
  fixture/data into the test's own hunk (delete a one-caller shared helper if that is what
  it takes). Naming the helper in prose re-files the call as an undefined name on the next
  pass; inlining terminates it. A constant that lives in the SIBLING module under test is the
  same shape: name its declaration (path + line) in the hunk AND assert its shape right there
  (`assert len(CONST) == 40`), so the hunk proves the premise instead of citing it. Assert the subject file exists + functions callable,
  derive expectations from the in-range source of truth, and exit a refused
  close via `rereview_change` (NEW note + evidence), never an unchanged
  `end_change`. Mechanics: `references/close-gate-review.md`.
  **A close refusal that lists blobs "never judged" is RESUMABLE, not a failure** —
  the per-close budget covers only a few blobs and the message says it continues from
  where it stopped. Call `end_change` again for the next batch; do not rewrite the
  material, re-roll the review, or open a new cycle. Verdicts are keyed by blob
  CONTENT, so a blob already judged is never re-judged.
  **Zero blobs reviewed does NOT mean the blobs already carry verdicts.** The
  message blames existing verdicts, but the usual cause is reviewer TIMEOUTS
  consuming the pass budget — large blobs time out intermittently and the next
  call gets a fresh budget. Confirm against the store (`blob_reviews`, keyed by
  the git blob sha) before rewriting anything: when no row exists for the blob,
  the remedy is simply to call `end_change` again, not to change the file.
- **The per-blob window cannot see git rename pairs** — a rename-heavy range makes
  EVERY renamed file come back as 'is this a rename? / confirm provenance'
  (scope-drift), and a constitution rule claiming 'the file list shows both
  paths' does not fix it because the window's file list genuinely lacks the
  pair. The window CAN read the file's own text: put an HTML-comment provenance
  line in each renamed file ('renamed from <old path> in the <sweep> sweep,
  commit <sha>; content predates the range') and re-review — the finding resolves
  on the file's own statement. Bulk-annotate all renamed files at once (git diff
  --name-status -M against the range base) instead of fighting one rereview at a
  time; the note is not in the per-blob material.
- **Documented keeps still get flagged** — the reviewer reads the keep contract
  literally: a kept token must carry its keep label ON ITS LINE ('kept name — …'
  / STALE), not only in a central keep-list doc. Label the token inline and
  verify the claim it rests on (e.g. the script that actually writes the kept
  path) before re-reviewing.

**Phase 2 — multi-OS:** hardcoded paths → portability helpers; systemctl vs
launchctl vs brew by host.
**Phase 3 — multi-role:** hook/enforcer changes tested in a throwaway repo;
role matrix (Titus/Joseph/Esther/Kustos) — verify none broken.
**Phase 4 — docs:** never document a command you have not executed; new script
→ register in fleet-update.sh; new auto-loaded skill → manifest; agent
workflow change → AGENTS.md/SOUL.md.
- **Protected agent-instruction files (AGENTS.md, CLAUDE.md, SOUL.md) are
  operator-gated writes.** A write to one fires an operator-approval prompt;
  if it times out without a response that is SILENCE, not consent. Do NOT
  retry the write, and never route it around the gate through terminal /
  execute_code / skill_manage. Draft the edit, hold it, and report it as
  BLOCKED pending explicit operator approval — an un-landed change is
  incomplete, not deferred.
**Phase 5 — final verification:**
- No dangling leftovers — DECIDE: land it, or state a decision backed by a
  measurement. Never land a peer's in-flight edits. **The mechanical leftovers
  are not yours to decide (2026-12-03):** worktrees/branches whose work is on
  origin/main, and dead worktree registrations, are removed by
  `agent-janitor.py` on every fleet sync. See what is left (report mode changes
  nothing, but it is an interpreter run, so do it inside your cycle):
  `python3 ~/.steadfaste-fleet/scripts/agent-janitor.py`. Only YOUR
  uncommitted work and your own unstarted task hand-offs (it lists them) need a
  decision.
- **Reconcile the FILE LIST against `git status --short` immediately before
  committing — an edited file left out of the pathspec ships a half fix.** Tests
  read the WORKING TREE; the commit carries only what you named, so a change whose
  one-line remedy in another file (a printed fix path, a map entry, an enum) was
  edited but omitted passes every test locally and lands incomplete. Account for
  every `M`/`??` YOU created; the ones that are not yours (a peer's in-flight edits,
  a pipeline-managed generated artifact) stay out of the commit and get an explicit
  pathspec, not a stash.
- **A pre-commit scan that flags a file you just committed but have NOT pushed is
  fixed by AMENDING, not by a cleanup commit.** A follow-up commit leaves the flagged
  blob in history (and on the public remote once pushed); the amend removes it. The
  tip then moves, so the review receipt no longer matches — re-close the cycle before
  pushing, and expect the per-blob reviewer to judge the changed blobs fresh.
- **A clean review receipt authorises the push ONLY as a LONE `git push` — any compound shape (pipe,
  redirection, `&&`, background, separator) is refused as unprovable and must fail closed.** Run the
  push alone, then verify separately. And the receipt is keyed to the commit SHA range: a `--rebase`
  pull rewrites the SHAs and invalidates it, while a merge preserves them — reconcile by merge
  (`git pull --no-rebase`) when a peer's unpushed commits are in the tree so their SHAs survive, then
  re-close for a fresh receipt before pushing. `git stash pop` is a working-tree WRITE like any other
  and needs its own begin_change before it. **A merge whose post-merge hook runs the
  auto-deploy can leave `.git/MERGE_HEAD` stale when the deploy outlives the terminal
  timeout** — the merge commit IS written (git log shows it), but git was killed before
  clearing the merge state, and the next `git commit --only` refuses with "cannot do a
  partial commit during a merge". The remedy is `git merge --quit` (clears MERGE_HEAD /
  MERGE_MSG, touches neither HEAD nor the tree) — never `git reset`, which would move
  HEAD off the commit the merge already made. **Stashing repo-side skill edits across a
  push creates a deploy-backup FAIL on the next push:** with the repo copy stashed, the
  deployed file looks "manually edited" relative to the older committed source, the
  deploy backs it up to `state/deploy-backups/` instead of syncing, and the push gate
  reports "doctor reports 1 failure" even though a manual doctor run read 0 FAIL — the
  fix is to pop the stash (restoring the repo-side versions) and re-run dogfood, not to
  chase the doctor's count. **Decide the change's FULL file list BEFORE
  the close:** a file you edit after the cycle closed belongs to no closed range, so its
  commit is refused at push (the receipt is written at close, keyed to the tip) until a
  LATER cycle closes over it — fold it in, or plan it as its own cycle.
- Symptom proof — the specific error/alert/blocker is gone, not just "compiles".
- Stale expected-lists cleaned (removed crons also removed from uninstall arrays).
- Doctor clean — `~/.steadfaste-fleet/scripts/fleet-doctor.py --quiet` (the
  deployed path is under `scripts/`, NOT `scripts/manage/` — guessing the
  manage/ subdir costs a wasted call); record its EXIT CODE and warning
  count, not just the ✅ lines. Warnings and info are not a licence to move on:
  fix or dispose (`--disposition ... --as deferred|deliberate`), BATCHED and
  LAST, after the push.
- **A push refused with "doctor reports N failures" naming Deploy sync / Checksum: <file> / Hook
  drift is cleared by the sanctioned dogfood, not by a disposition** — dispositions cover warn/info
  only, never FAIL, and there is no bypass. Run `bash ~/.steadfaste-fleet/scripts/fleet-dogfood.sh
  --force` (pull → deploy → doctor → verify; it skips the pull when unpushed local commits are
  present and exits 1 on any FAIL), then re-issue the push ALONE. That FAIL class is the deploy
  reporting that a mapped file's deployed copy no longer matches the source you just committed, so
  it appears whenever the change touched a deploy-mapped file (a hook, an installer, a registry, a
  router config) and running the dogfood IS the fix.
- Deploy, THEN push — that order, nothing committed in between (deploy-map
  files must match deployed tree). Run the doctor after deploy.
  **Evidence that can only be captured POST-deploy is the exception that proves
  the order:** push the code first, then record the deployed-path exercise and
  commit that evidence AFTER the push. The rule forbids commits BETWEEN deploy
  and push (which would desync the deploy-map), not after it — and the evidence
  still lands before the close, which is what the close gate requires.
- Verify the landing: `verify-landed.py --repo . --base <previous tip>`
  (receipt + deploy-map copies + origin equals tip).
- Pushed — `git log --oneline -1 origin/main` shows your commit; load
  `shared-repo-push-gates` BEFORE the first push attempt.
- Gate scoping: a host-wide gate whose remedy requires a Hermes session stays
  repo-scoped; widen only when any user's remedy exists.

**Phase 6 — reflexion:** run the nine questions; LOW/ZERO → fix before
delivering. Ask: "What is the most likely thing I got wrong?"

## Anti-patterns

"I tested it manually" · "agents won't see that message" · "the rest is
trivial" · "docs later" · "the hook didn't catch it" · "I'll write a migration
script" (the commit IS the migration) · "worked from my repo terminal" (test
from the deployed path).
