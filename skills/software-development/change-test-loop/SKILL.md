---
name: change-test-loop
description: |
  Small changes with real verification, bounded retries, self-healing.
  One change at a time. Never batch. Never skip verification.

  Triggers: 'fix tests', 'make tests pass', 'refactor', 'change-test loop', 'debug failing test'
version: 1.3.0
author: Titus (Steadfaste)
---

# Change-Test Loop

## Core

One change at a time. Never batch. Never skip verification. Never loop indefinitely.
**Never ask "do you want tests?" — testing is mandatory, not optional.**

### Golden Rule: Test Before You Tell

**Never declare a feature "done" to the user without having written AND passed tests for every new artifact you created.** This is the most commonly violated rule and the one users notice fastest.

For a backend endpoint: write endpoint tests first, run them, confirm pass, THEN say it's ready.
For a frontend page: add the API function mock + i18n mock to the test file, run the test, THEN commit.
For multi-layer features: test each layer before moving to the next.

**Concrete scenario that triggers this rule every time:**
```
- Write a new PUT/DELETE endpoint + frontend edit/delete buttons
- Run only the pre-existing test suite (which passes)
- Tell the user "done"
- User asks "did you test?" because there are zero tests for the new code
- This wastes trust. Do not let it happen.
```

**The litmus test:** After finishing your last code change, ask yourself: "If the user asks 'did you test this specific new code?', do I have a test-run output to show them?" If the answer is no, stop and write the tests before reporting.

### NEVER Ask "Do You Want Tests?"

**Testing is not optional.** You must never pause to ask the user "do you want tests?" or "should I run E2E?" or "shall I write unit tests for this?" — the answer is always yes, and asking wastes their time.

Instead, use the Test Decision Matrix below to automatically determine what kind of test to write and run. If you aren't sure which test type applies, pick the cheapest one that would fail if this change broke — never punt to the user.

**Exception:** Only ask if the project literally has zero tests and no test infrastructure (no pytest.ini, no jest.config, no Playwright config, no ./run test target). Even then, ask once, then apply the answer to all future changes in that session.

### Test Decision Matrix

When you finish writing code, determine the change type and execute the corresponding test automatically — no questions asked.

| Change type | Required test | Example command |
|---|---|---|
| New backend endpoint / route | API endpoint test (pytest + TestClient) | `pytest tests/test_route.py -v -k "test_new_endpoint"` |
| New frontend page / component | Component test (Vitest + RTL) | `pnpm --filter <package> test -- -t "new page"` |
| New DB model / migration | Model test + migration dry-run | `pytest tests/test_models.py -v` + `alembic downgrade && alembic upgrade` |
| Bug fix (backend) | Regression test reproducing the bug | `pytest tests/test_route.py -v -k "test_regression"` |
| Bug fix (frontend) | Component test for fixed behavior | `pnpm test -- -t "fixed behavior"` |
| Refactor (backend) | Run the tests the selector picks; a full run only when it says so | `fleet-test.sh` |
| Refactor (frontend) | Run the affected tests (full suite only when needed) | `pnpm test` |
| Auth / data-fetching change | E2E test + browser session check | `pnpm e2e -- -g "auth"` + navigate/logged-in/logged-out |
| Docker / compose change | Build + container health + E2E | `./run build && ./run e2e` |
| Config / env change | E2E test that exercises the config | `pnpm e2e -- -g "config"` |
| Cross-layer feature (backend + frontend) | API test + component test + E2E | All three, in that order |
| API function update (frontend) | Update mock + component test | `pnpm test -- -t "updated function"` |
| UI-only change (no data flow) | Component test + visual check | `pnpm test -- -t "component"` |
| Script / CLI tool change | Run the script with test inputs | `bash script.sh --test` |

**When in doubt, choose the cheapest test that fails when the behaviour breaks.** Add an E2E test only when the
E2E rule below asks for one. Every test runs again on every later change that selects it, so a slow or repeated
test is paid for many times. A missing test is still worse than a slow one: never use cost as a reason to ship
untested code.

**Before writing or editing a test, load the `test-writing` skill.** It covers whether a new test is needed or
an existing one should be extended, what a test may cost, and how to fix a slow one. This skill covers which
tests to run and when.

### E2E Decision Rule

Run E2E tests automatically when:
- Any auth-related code changed (login, logout, session, middleware, token handling)
- Any data-fetching code changed (API hooks, SWR/React Query calls, server actions)
- Any middleware or route guard changed
- Docker/compose file changed
- Any cross-layer feature was added (backend endpoint + frontend page)
- The change touches the flow a user would go through end-to-end

Do NOT run E2E for:
- Pure refactoring that doesn't change behavior
- Script/CLI changes
- Config-only changes (unless config affects auth/data flow)
- UI-only changes with no data interaction

### Frontend API Mock Rule

When you update or add a frontend API function (tRPC, fetch, React Query hook), you MUST:
1. Update or create the corresponding mock in the test file
2. Add any new i18n translation keys to the i18n mock
3. Run the component test to verify it renders with the new data
4. If the new API function changes data flow (not just display), write an E2E test too

Do not run only the pre-existing test suite. If the test file doesn't exist yet, create it.

## Workflow Loop

```
inspect → change → test → fix → retry → fallback (once) → verify → report
```

## New Feature Delivery

When adding **new** functionality (endpoints, frontend pages, services) — not fixing existing code — the workflow extends:

```
branch → build → write tests → run tests → fleet-test.sh → push → report
```

### Step 0: Create a feature branch

Before writing any code, create a `titus/<slug>` branch:

```bash
git checkout -b titus/<slug-describing-change>
git push -u origin titus/<slug-describing-change>
```

Push early and push often. The repo's auto-PR workflow creates a draft PR from `titus/*` branches — Moses reviews and merges when ready.

**Never push to `main`.** Not even for quick fixes. Every change gets its own branch.

### Critical Rule: Test Before You Tell

Never declare a feature "done" to the user without having written **and passed** tests for it. This means:

1. **Write the feature code** — backend routers, frontend components, i18n keys, etc.
2. **Write tests** for the new code — backend endpoint tests (pytest), frontend component tests (Vitest + RTL), update test mocks for new imports/translation keys
3. **Run the new tests** — verify every one passes
4. **Run the tests the change needs** — `fleet-test.sh` picks them; it starts a full run only in the cases listed under "Test Order"
5. **Only then tell the user** it's ready

**What NOT to do:** Write the feature, run only the pre-existing tests, declare done. The user will spot this and call it out.

If the feature involves multiple layers (backend endpoint + frontend page + i18n), write and run tests for each layer before moving to the next.

## Workflow

### 0. No baseline run

Do not run the full suite before a change to "capture the current state": the host runs one full suite per new `origin/main` tip, and its result is the baseline. If your targeted run shows a failure your change did not cause, check that result before spending time on it; a failure that is already on main is still yours to fix or report once you touch the repo.

### 1. Inspect relevant files — identify smallest safe change
### 2. Make only that change
### 3. Run narrowest relevant test
### 4. If fail: read exact error → classify (syntax/compile | logic | test-mismatch | missing dep/config | environment | data/state) → fix root cause → rerun same test
### 5. Max **2 retries** per task. Retry only when failure is understood and fix is small.
### 6. If retries fail: **one fallback attempt** (simplify, revert+reimplement, adjust test expectation) — still small, no scope expansion
### 7. If narrow passes: `fleet-test.sh` (the selected tests; a full run only when it says so) → lint/typecheck
### 8. If a failure appeared, diagnose and fix it before declaring done
### 9. Report

### Adding or changing a test in the loop

Load `test-writing` first. In short: the test goes in the file that already tests the subject; pytest must collect it (`def test_...`, not a `main()` script); no `time.sleep`; setup that tests only read is a module or session fixture; cases are rows of one `parametrize` table at the cheap level; the tests your change makes obsolete are deleted in the same change. Before committing run `python -m pytest <file> --durations=10` and look at what your test costs.

## Silent runs are defects: progress by default

Any test run longer than a minute must print a progress line at least every 60 s (KST clock, done/total, %, pass/fail/skip, elapsed, ETA from the previous run, the running test, the slowest so far) and write `.pytest_progress.json`. Wire it in every repo you touch by default, not by flag:

- Copy `templates/fleet_pytest_progress.py` to `tests/plugins/` and `templates/test_pytest_progress.py` to `tests/`; set `addopts = ... -p fleet_pytest_progress` and `pythonpath = tests/plugins` in the pytest config; git-ignore `.pytest_progress.json` and `.pytest_durations.json`. (The fleet repo already has it.)
- Run long suites in the background with output to a log (`> run.log 2>&1 &`), tell the operator `tail -f run.log`, and report the `[progress` lines yourself every few minutes. A wrapper that uses `capture_output=True` is a silent run: stream with Popen instead.
- ETA uses history only when it covers at least 80% of the run; a test over ~60 s is marked slow with a recorded reason.

A test run must also leave the machine usable. After collection the heartbeat plugin takes a host-wide slot (`lib/heavy-slot.py`) and runs at low priority: the quick lane when the selected tests are estimated at 120 s or less (a test without a recorded duration is counted high, so a new test file still runs quick; stopped after 300 s; run the same command again and that rerun takes the long lane), else the long lane (stopped after 3,600 s). When the lane is full the run queues with no time limit, prints its position and latest start time, and always runs: do not retry or cancel it. Exit 124 means it was stopped at its cap, not that a test failed, and nothing reruns it: run it again yourself. `fleet-dogfood.sh` uses its own deploy lane; wrap any other heavy command with `heavy-slot.py run -- <cmd>`. Queue priority (`next`, `top`) is used only when the operator asks. The tick shows `load N/Mcpu rss XMB` and says `HOST SATURATED` when the 1-minute load passes 160% of the CPUs (load 16 on 10 CPUs) (`STEADFASTE_MAX_LOAD_FRACTION`); when you see it, stop adding parallelism and fix the cause instead of waiting it out:

- Parallel workers (`pytest -n`, xdist) at most half the cores, never `-n auto` on a shared host; start long runs with `nice -n 10`; cap library thread pools with `OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`OPENBLAS_NUM_THREADS` (torch: `torch.set_num_threads`).
- One long suite at a time per host. Never start a second copy while one runs, and never leave a background run unwatched.
- Memory: tests load fixtures, not real datasets or models; a test that needs gigabytes is marked slow. Watch the tick's `rss` (pytest's own peak); on Linux add `ulimit -v` or a cgroup limit for runaway tests.
- Tests that spawn processes must reap them (`terminate()` then `wait()`); an orphaned child from a failed test keeps burning CPU after the run ends. Check with `pgrep -f pytest` afterwards and stop only what you started, by pid.

Contract, pitfalls (fd-capture swallowing ticks, nested runs, stale "~N min" claims) and verification: `references/test-progress-heartbeat.md`.

## Test Order

In the steadfaste-fleet repo the **full suite** step runs on the CI box: commit, then
`bash ~/.steadfaste-fleet/scripts/ci-offload.sh` (exit 0 is a pass). Run only the tests
for the files you changed on the dev host. Other repos run their full suite locally.

```
single test → test file → fleet-test.sh (selected tests) → lint/typecheck
```

`bash ~/.steadfaste-fleet/scripts/fleet-test.sh` selects the test files a change needs (`lib/test-select.py`: a changed test file, every test that names a changed file, one import hop, and the repo's optional `ops/test-map.txt`), prints the reason for each, and runs them. `--dry-run` prints only. A **full run** is needed only when the change touches an always-review path or test infrastructure (`conftest.py`, `pytest.ini`, `tests/plugins/`, requirements files, `ops/test-map.txt`, the selector, `heavy-slot.py`), or the selector says `full-required` (a changed code file no test names, or a selection above 40% of the suite). `fleet-test.sh` then starts it in a clean worktree of HEAD (commit first; `--full` forces one). A full run also takes in all work already merged into the repo's main branch, on a `land/<time>` branch: if it passes, land that branch; `--alone` tests only your commit. After landing, the host runs one full suite per new `origin/main` tip; you do not.

Prefer `./run <command>` over direct tool invocation. When running tests that require environment variables (DB ports, API keys), use the project's `./run` wrapper — direct `.venv/bin/python` calls often miss required env setup.

## Pre-existing Failures Policy

When a run reveals pre-existing failures:

- **Fix them.** Remove obsolete tests that test removed functionality. Fix assertions that broke due to refactoring. Do not leave them broken.
- **When to delete a test:** A test that tests a feature that was intentionally removed (model deleted, endpoint removed, feature moved to another service) should be deleted, not fixed. Its purpose no longer exists.
- **When to merge or remove a duplicate:** only with the proof the `test-writing` skill asks for. Never delete a test because it is slow or failing.
- **When to fix a test:** A test that tests an existing feature but has incorrect assertions or unhandled edge cases should be fixed.
- **Verify the selected tests pass** after all fixes before moving on (`fleet-test.sh`).

## Confidence Score

**3** (confirmed by exact error/failing test/code inspection) → apply small fix
**2** (plausible) → gather one more piece of evidence first
**1** (weak guess) → do not edit
**0** (no evidence) → stop, report blocker

Never edit below 3 unless diagnostic and reversible.

## Stop When

Test passes and verified | retry limit hit | failure unclear | fix exceeds scope | dependency missing | destructive action needed

## Interactive Flow Verification

E2E tests (Playwright) can pass while interactive flows are broken. Common reasons:
- CORS misconfiguration in production Docker vs test setup
- `API_BASE` URL points to wrong port in deployed container
- Auth token storage key changed but old key still in localStorage
- Middleware intercepts API routes (check matcher excludes `/api`)
- `NEXT_PUBLIC_*` env vars baked at build time differ between dev and prod

**Rule:** After deploying any auth or data-fetching change, do a **browser session check**:
1. Navigate to the page as a logged-out user
2. Navigate to the page as a logged-in user
3. Submit at least one form end-to-end
4. Check browser console for CORS/network errors

Do not rely solely on `curl` or E2E tests for interactive flows — they don't run in the browser's cross-origin context.

## Anti-Patterns

Infinite retries | guessing fixes | batching changes | skipping narrow tests | jumping to full suite | hiding failures | simulating outputs | copying a test to change one input (parametrize it) | rebuilding the same expensive setup in every test | E2E-only verification for auth flows

## Report Format

```md
## Result
## Files changed
## Verification
## Retries: X/2
## Confidence: score + evidence
## Unresolved
## Notes
```
