---
name: writing-tests
description: "Write tests that run, run fast and are not duplicates. Load before adding, changing, merging or deleting any test, and for the periodic test-suite review. Triggers: 'add a test', 'write tests', 'regression test', 'slow tests', 'test cleanup', 'de-duplicate tests', 'test review'."
version: 1.0.0
category: software-development
author: Steadfaste Fleet
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [testing, pytest, speed, duplication, test-review]
    related_skills: [tdd, change-test-loop, hermetic-python-testing, test-seed-uniqueness, execute-right]
---

# Writing Tests

Every test is run thousands of times by every agent, so a test costs more than the change that added it. This
skill is how to add a test that earns its place: it runs, it is fast, and it says something no other test says.

It covers where a test goes and what it costs. The other test skills cover the rest, and this one does not repeat
them:

| Question | Skill |
|---|---|
| What is worth testing, and at which seam? Red before green. | `tdd` |
| Which tests do I run for this change, and when? | `change-test-loop` |
| How do I keep a test off real state, credentials and network? | `hermetic-python-testing` |
| How do I keep seed rows from colliding? | `test-seed-uniqueness` |

The numbers below were measured in steadfaste-fleet on 2026-12-29
(`docs/reviews/test-suite-review-2026-12-29.md`). The rules apply in every repo.

## Before you write a test

1. **Find the file that already tests this subject.** `grep -rl "<module or script name>" tests/`. Add your test
   there. A new test file is for a new subject (a new module, script or command), not for a new bug, cycle, slice
   or ticket. Files named after a fix (`test_<thing>_regression_1234.py`) are how a suite reaches 536 files.
2. **Check that the claim is not already tested.** Read the test names in that file. If one covers your case,
   extend it or add one row to its `parametrize` table. If your test replaces an older one, delete the older one
   in the same change.
3. **Pick the cheapest level that can fail for the right reason.** In order of cost:

   | Level | Typical cost | Use it when |
   |---|---|---|
   | Call the function in-process | under 10 ms | the logic is the claim (the default) |
   | Load the script as a module and call `main(argv)` | 10 to 50 ms | arguments and exit code are the claim |
   | Start one subprocess | 50 to 300 ms each | the claim is about the process: a shell script, the interpreter line, the environment |
   | Build a real git repository | 0.2 to 1 s | the claim is about git's own behaviour (hooks, merges, refs) |
   | Run an installer or a server | seconds | once per subject, as its end-to-end test |

   One end-to-end test proves the wiring. The cases (ten inputs, five refusals) go one level down, where each
   costs milliseconds. Ten cases at the subprocess level is the most common way a file gets slow.

## Rules

### 1. pytest must collect it

Write `def test_<what_it_claims>():` with plain `assert`. Do not write a script with `main()`, `check(name, got,
want)` and an exit code: pytest imports that file and runs none of its checks, and a green full run then says
nothing about it. 29 files in steadfaste-fleet were like that, 4,850 lines that no pytest run executed.

- A file named `test_*.py` holds pytest tests and nothing else.
- A one-time proof, a reproduction or an evidence capture is not a test. It goes in `ops/evidence/` (or the repo's
  equivalent) and is named for what it is. Do not leave `run_*_repro.py` or `test-*.sh` files in `tests/`.
- A shell test that must stay a shell script gets one pytest test that runs it and asserts the exit code, so the
  suite runs it. In steadfaste-fleet: add its name to `tests/test_shell_suites.py`, or call
  `assert_script_passes(path)` (`tests/plugins/script_checks.py`). A script nothing runs is deleted.
- The file is inert on import: no work at module level, no `sys.exit`, no module-level load of code that can
  exit. One such file ends collection for the whole suite (measured: an import that needed an agent identity
  stopped collection at 2,140 of 8,607 tests). Load the subject inside a fixture.

Check: `python3 ~/.steadfaste-fleet/scripts/quality/test-suite-audit.py --check` (in steadfaste-fleet,
`tests/test_test_suite_audit.py` enforces it).

### 2. Time budget per test

| Time | Meaning |
|---|---|
| under 0.1 s | the target for a unit test |
| up to 1 s | fine for a test that starts a process or builds a repository |
| over 5 s | needs a reason in the docstring; first try the level below |
| over 60 s | carries `@pytest.mark.slow("<why>")`, or it is split |

Measure before you commit: `python -m pytest <your file> --durations=10`. If your file adds more than a few
seconds, find out which test and why.

### 3. Never wait on the clock

No `time.sleep` to let something happen. It is slow when the machine is idle and flaky when it is busy.

- Time passing: pass the clock in (`now=` argument, a `clock` seam) and move it. See `hermetic-python-testing`
  rule 2.
- Waiting for a process or a file: poll for the condition with a short interval (10 ms) and a deadline, and fail
  with a message at the deadline. Or use an event, a pipe or `proc.wait(timeout=...)`.
- A timeout under test: set the timeout to milliseconds through the subject's own parameter. Do not wait out the
  production default.

### 4. Pay for setup once

- Setup that tests only read (a loaded module, a parsed manifest, a built template repository) is a
  `scope="module"` or `scope="session"` fixture. Per-test setup is for state the test changes.
- A git repository each test changes: build one template in a session fixture and copy it into `tmp_path` per
  test (`shutil.copytree`), not `git init` plus commits in every test.
- Do not copy a helper into your file. `_load` (load a script as a module) was defined in 75 test files and
  `_run` in 26. Put a shared helper in the tests' shared module or `conftest.py` once and import it; if it is not
  there yet, move it there in your change instead of making the next copy.
- A session fixture that builds a large tree deletes it at its end. What is left to pytest is deleted when some
  later run exits (a 0.2 s file took 54 s after a full run).
- Do not add an `autouse` fixture to the root `conftest.py` for one file's need: every test in the suite pays
  for it.

### 5. One table, not copies

Cases that differ only in input and expected output are one test with `@pytest.mark.parametrize` and an id per
row. Two test functions with the same body are a defect (the audit lists them). Parametrize at the cheap level
only: a table of 40 rows over a test that starts a subprocess is 40 subprocesses.

### 6. One claim per test, and the name says it

The name states the behaviour (`test_a_stale_lock_is_released`). The test fails for one reason. A test with no
assertion proves only that nothing raised: assert the result, the exit code or the refusal. Expected values come
from a literal or the spec, never from the code under test (`tdd`, anti-patterns).

### 7. Safe beside other tests

Tests must pass in any order and beside other runs, or the suite can never be run in parallel.

- Files go in `tmp_path`. Never a fixed path in `/tmp`, the repository or the home directory.
- Do not look for or kill processes by a fixed command line (`pgrep -f "sleep 47"`): two runs on one host then see
  and kill each other's. Put the process id in the pattern, or keep the pid.
- Do not check a real shared file to prove that you left it alone: another session may write it at that moment.
  Point the subject at a stand-in and check that.
- Patch by name when the test runs (`monkeypatch.setattr("pkg.mod.func", ...)`). A module object imported at the
  top of the file may be stale once another file has reloaded the package.
- Ports: bind port 0 and read the port back. Never a fixed number.
- Environment: `monkeypatch.setenv`, never a bare `os.environ[...] = ...`.
- Every process you start is stopped and waited for in a `finally` or fixture teardown.
- A test that needs a service the host may not have (a database, docker, a deployed tree) skips with a reason
  that names what is missing. It does not fail and it does not pass silently.

### 8. Removing is part of the work

- You changed behaviour: delete or rewrite the tests of the old behaviour in the same change. Do not leave them
  skipped.
- You deleted a module or script: delete its tests.
- A test that only asserts that a file contains a string (a "source grep" test) is the weakest kind. Keep it when
  the text is the contract (a documented command, a registry line). Replace it when the behaviour can be run.
- Do not delete a test to make a run green. Deleting needs a reason you can state: the behaviour is gone, or
  another named test proves the same claim.

## Verify before you commit

```bash
python -m pytest <your test file> --durations=10        # passes; nothing unexpectedly slow
python -m pytest <your test file> -p no:randomly -q     # and passes when run alone
python3 ~/.steadfaste-fleet/scripts/quality/test-suite-audit.py --check    # no file without a test; nothing over 60 s unmarked, if durations were recorded
bash ~/.steadfaste-fleet/scripts/fleet-test.sh          # the tests your change needs (change-test-loop)
```

Then answer in your report: which existing file did the test go in (or why a new one), what does one run of it
cost, and which test did it replace, if any.

## Periodic test review

Run it when the full suite's time has grown, and at least once a month in an active repo. For steadfaste-fleet the
weekly job `orch-weekly-test-audit` (Mondays 09:20) sends what is new since the last audit and leaves the full report in
`~/.steadfaste-fleet/state/test-audit/report.md`: start from that at step 3.

1. Get durations: the last full run already wrote `.pytest_durations.json` in the checkout. In steadfaste-fleet
   the full run is on the CI box; do not start one on the dev host for this.
2. `python3 ~/.steadfaste-fleet/scripts/quality/test-suite-audit.py --repo . --out <report.md>`.
3. Work the report from the top, one small change per item, each verified by running the files it touched:
   - **Slowest files first.** Half of the time is usually in a few dozen files. For each: move the cases one
     level down (rule 3 of "Before you write"), share the setup (rule 4), remove sleeps (rule 3).
   - **Never-run files.** Convert to pytest, delete, or move out of `tests/`. Remove the line from
     `ops/test-audit-allow.txt` in the same change.
   - **Duplicate test bodies and copied helpers.** Merge them.
   - **Families of one- and two-test files.** Merge into the subject's file.
4. Record the before and after totals in the review document. A review that did not make the suite faster or
   smaller says so.

## Pitfalls

- **"Over-testing costs a few seconds."** It costs those seconds on every run by every agent for the life of the
  repo. Test the claim once, at the cheapest level.
- **A new file because the old one is long.** Length is not the cost; process starts and setup are. A long file
  of fast tests is fine.
- **Speeding a test up by weakening it.** A mock that replaces the thing the test was about makes the test fast
  and empty. Lower the level only when the claim still fails for the right reason: run it against the unfixed
  code and watch it fail.
- **Marking a test slow instead of fixing it.** The mark is for a test that cannot be made cheaper. Say why in
  the mark's argument.
