---
name: test-writing
description: "Use before writing, editing, merging or deleting any test, and when a test is slow. Decides whether a new test is needed, its cheapest form, its time limit, and how to fix slow or duplicate tests."
version: 1.1.0
category: software-development
author: Steadfaste Fleet
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [testing, performance, fixtures, deduplication, pytest]
    related_skills: [change-test-loop, tdd, hermetic-python-testing, test-seed-uniqueness]
---

# Test Writing

A test is worth keeping when it fails for a real defect that no other test catches, and costs as little time
as that allows. Every test runs again on each later change that selects it.

Other skills cover the rest: `change-test-loop` (which tests to run and when), `tdd` (red, green, and what a
good assertion is), `hermetic-python-testing` (keeping tests off real files, network and clocks),
`test-seed-uniqueness` (database seed data).

## 1. Before adding a test

1. Name the defect it must catch, in one sentence. If you cannot, do not write it.
2. Search for tests that already drive that code: `grep -rln '<function, script or flag>' tests/`.
3. Take the first option that fits:
   - **An existing test already fails for this defect:** add nothing. Break the code to confirm it fails.
   - **An existing test runs the same path with other input:** add a `parametrize` case.
   - **An existing test already makes the same expensive run:** share that run through a fixture and assert on
     its result.
   - **Nothing covers it:** write a new test, in the existing file for that module. Create a file only when
     there is none.
4. See it fail without the fix, for the right reason.

Do not write tests for the language, a library, a constant equal to itself, or the exact wording of a message
nobody depends on.

## 2. Use the cheapest form that can catch the defect

| Form | Use it for |
|---|---|
| Call the function in the test process | Logic, parsing, decisions, error handling. The default. |
| Call `main(argv)` in the test process | Arguments, exit codes, printed output |
| One subprocess | Shell scripts, real process behaviour, import and environment problems |
| Real git repository, database, install or browser | Only the behaviour that needs the real thing |

Test the many input cases in the cheap form, and keep one or two tests in the expensive form to show the parts
are connected. If code can only be tested through a subprocess, move its logic into a function first.

## 3. Time limits

Measure every test you add or change: `pytest tests/<file> -q --durations=10`.

| Time for one test, setup included | What to do |
|---|---|
| under 0.1 s | Normal |
| 0.1 s to 1 s | Fine for a subprocess or real git. A logic test this slow has a hidden wait or a needless process. |
| 1 s to 5 s | Say in the docstring what needs the time |
| over 5 s | Fix it with section 4. If it stays over, the docstring says what was tried. |

These limits come from this repo's recorded times on 2026-12-29: the 2,366 slowest of 9,068 tests (0.1 s or more)
took 96% of all test time, and the 114 tests of 5 s or more took 48%. So one slow test matters more than
hundreds of fast ones. Work from the top of the list.

## 4. Make a slow test fast

Find where the time goes before changing anything (`--durations=10` lists setup and call separately; read the
script the test runs). Then:

| Cause | Fix |
|---|---|
| Each test repeats the same install, clone or build | Build it once per session and give each test its own copy. In this repo use the `prepared_env(key, build)` fixture in `tests/install_paths/fleet_fixture.py`. |
| Each test repeats the same read-only command | Run it once in a `scope="module"` fixture that returns the result; keep the separate assertions as separate tests |
| A real wait: sleep, lock, poll, retry, timeout | Make the wait settable and set it near zero. Check for a second place that sets it. |
| A new process for every input case | Call the function directly, or pass all cases to one process and check each result |
| Large generated input | Use the smallest input that still fails without the fix |
| A timing or stress test | Keep one, with a size that shows the growth. Do not repeat it for every variant. |
| Random or generated cases | Fix the seed and limit the number of cases, not the elapsed time |

Shared state must not leak. Give tests a copy, or share only what no test changes. A test that prepares the
machine *before* the expensive step has to do that step itself.

Do not make a test fast by weakening it: no removed assertions, no mock of the thing under test, no `skip`, and
no "slow" mark that means nobody runs it.

## 5. Merge and delete duplicates

Similar names or similar code do not make two tests duplicates. They are duplicates when every defect one
catches, the other catches too.

1. Write down what each test would catch.
2. Merge them into one parametrized test, with an `id` for each case so a failure still says which one broke.
3. Prove nothing was lost: break the code once for each merged case, see that case fail, and restore the code.
4. In the commit message, list each removed test and the case that replaces it.

Delete without a replacement only when the feature was removed on purpose. Never delete a test because it is slow,
flaky or failing.

## 6. Let the test selector find it

`fleet-test.sh` picks the tests that name a changed file. So:

- Name the file under test in the test (its path or its import). Otherwise a change to that file runs no test
  and forces a full run.
- Do not name files the test does not exercise: each mention makes the test run on every change to that file.
- Keep one subject per test file. A mixed file runs in full for each of its subjects.

## 7. pytest must collect it, and it must be safe beside other tests

- Write `def test_<claim>()` with `assert`. A `test_*.py` script with `main()` and its own `check()` is imported and
  never run. A shell test needs one pytest test that runs it: in this repo, add its name to
  `tests/test_shell_suites.py`.
- No work at import time and no `sys.exit`: one such file ends collection for the whole suite.
- The full suite runs on several workers. Files go in `tmp_path`, ports are bound as 0 and read back, processes are
  stopped by pid and never by a fixed command line, and environment changes go through `monkeypatch`.
- Put a shared helper in `conftest.py` or `tests/plugins/` once. Do not copy it into your file.
- A session fixture that builds a large tree deletes it at the end; otherwise a later run pays for that.
- A test that needs something the host may lack skips and names what is missing.

## 8. Periodic test review

In steadfaste-fleet the job `orch-weekly-test-audit` (Mondays 09:20) sends what is new since the last audit and
leaves the full report in `~/.steadfaste-fleet/state/test-audit/report.md`. In any other repo, run the suite once and
then `python3 ~/.steadfaste-fleet/scripts/quality/test-suite-audit.py --repo . --out <report.md>`.

Work the report from the top, one small change per item, and run the files each change touched:

1. **Slowest files:** section 4. Half of the time is usually in a few dozen files.
2. **Files and scripts nothing runs:** convert, delete, or move out of `tests/`.
3. **Duplicate tests, copied helpers, families of one- and two-test files:** section 5.

Record the total time before and after. A review that made the suite neither faster nor smaller says so.

## Before you commit

- [ ] I searched for an existing test and extended it where one fitted
- [ ] I saw the test fail without the fix
- [ ] I measured it, and it is within the limits in section 3
- [ ] It waits for nothing real, and shares expensive setup
- [ ] Each removed or merged test has a named replacement
- [ ] `test-suite-audit.py --check` is clean
- [ ] I ran `fleet-test.sh`
