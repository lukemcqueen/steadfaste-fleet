# Test suite review, 2026-12-29

Why: full runs were slow, slow tests kept coming back, and nothing showed where the time went. This review measured
the suite, fixed the largest costs and left a tool and a skill so the next review starts from numbers.

All times are from one cloud container with 4 CPUs, not from a fleet host. Compare them with each other, not with
esther.

## Result

| | Before | After |
|---|---|---|
| Full suite, wall time | 18 min 28 s (one process) | 3 min 50 s (three workers, through `ci-run-tests.sh`) |
| Sum of all test times | 1,097 s | 597 s, on three workers that compete for the CPUs |
| Tests of 1 s or more | 211 | 144 |
| Tests of 5 s or more | 30 | 3 |
| Slowest test | 30.1 s | 8.1 s |
| `test_*.py` files in which pytest finds no test | 29 | 7, each listed with its reason |
| Shell test files that nothing ran | 20 | 10 |
| A 0.2 s test file right after a full run | 54 s | 0.4 s |
| Tests | 8,610 | 8,685 |

The suite did not get smaller. The test bodies are almost all distinct; the waste was in waiting, in setup and in
running on one process.

## What cost the time, and what was done

- **Half of the time was in 16 of 505 files.** The largest was `test_heavy_slot.py` (96 s; now 42 s).
- **Waiting on the clock.** Servers stopped with a 0.5 s poll, retries waited their production delay, jobs "held for
  N seconds". Tests now set the interval through the subject's own setting or end on an event.
  New settings, defaults unchanged: `PUSH_METRICS_RETRY_DELAY_S`, `LOOP_RETENTION_BUSY_MS`,
  `CI_OFFLOAD_START_POLL_SECONDS`, `STEADFASTE_HEAVY_TICK` (`docs/env-vars.md`).
- **The same work repeated.** The installer tests cloned the repository for every case, the scope-evidence and
  release-path tests scanned the tree again per test, the gateway parity test ran the nested suites twice, and the
  PII guard rescanned unchanged files. Each now does it once.
- **A process per case.** `test_write_class_parity.py` started an interpreter for each row; the cases now run
  in-process and one test still drives the command line.
- **One process.** `ops/scripts/ci-run-tests.sh` runs the full suite, and selections of 20 files or more, on three
  workers (`CI_RUN_TESTS_WORKERS`). The workers used 325 MB together here; the box cap is 3 GB.
- **Hidden clean-up.** pytest deletes old temp trees when a later run exits, so the next quick run paid up to 54 s
  for the last full run's 2.5 GB. Passing tests' directories now go at once and the installer fixtures delete theirs.

A second pass on 2026-12-30 took the tests still over 5 s (the "After" column includes it). For the rewritten tests that
guard a timeout, a kill or a retry, the guarded code was broken on purpose and the test still failed. The three left do
real work: the gateway surface run whole for its evidence, a collection on a bare host, and 24 runs of the Claude
installer.

## Tests that never ran

29 `test_*.py` files were scripts with their own `check()`. pytest collected no test in them; 28 ran no check at all,
one ran its checks while being imported. 22 now
run through `tests/plugins/script_checks.py`, in a throwaway home; two of them took 32 s and 17 s of plain waiting and
take 1 to 2 s now. A check that such a script skips on a host is shown as a pytest warning. Ten shell suites run through `tests/test_shell_suites.py`.

The 7 that are left are in `ops/test-audit-allow.txt` with the reason. A new file of this kind fails
`tests/test_test_suite_audit.py`.

## Tests that broke beside other runs

- `test_heavy_slot.py` found its jobs with a host-wide `pgrep -f "sleep 47"`. Three copies at once failed 2 to 3 tests
  each; with the process id in the pattern all three pass.
- `test_blob_review_concurrency.py` watched the host's real database for changes made by anyone.
- `test_auditor_immutability_symlink.py` patched a stale module object when other files ran first.

## For the operator: not done here

Nothing in this list was deleted, because each needs a decision or a live host.

1. **Tests wrote to the live governance store: fixed 2026-12-30.** A probe in a full run found 12 test files opening the
   real `loop-governance.db` for writing and 4 more read-only (the "about 35" first written here counted tests), plus
   writes to `loop-events/`, the daemon stamp, a lock file, and enough lines to rotate the real log away. The suite now
   runs in a stand-in home (`tests/plugins/stand_in_home.py`); the same probe then finds none. An independent review
   found 0 critical, 0 high, 3 medium and 3 low; all six were fixed. Test files run as scripts, outside pytest, still
   use the real home. Rows that earlier runs left in a host's database are still there.
2. **Shell suites that fail here**, most of them out of date since the bulk rename:
   `test_migrate_home_dirs.sh` (moves `steadfaste-fleet` to `steadfaste-fleet`), `test-security-posture-banset.sh`
   (the block it extracts is gone), `test-consolidate-env.sh`, `test_install_codex_mcp.sh`, `test_pi_mcp_installer.sh`,
   `falsify-scope-gate-tests.sh`. Only the first two causes were looked into.
3. **Shell suites that need docker or a live service**, not run: `test-dashboard.sh`, `test-learning-ledger-cli.sh`,
   `test-mycortex-mem-schema.sh`, `test-reflexion-gate-e2e.sh` (it exits 0 even when its clean-up fails).
4. **11 Python scripts in `tests/` that nothing names** (`run_*_repro.py`, `run_*_probe.py`, `prove_*.py`,
   `test-*.py`). They look like one-time proofs and belong in `ops/evidence/` or in the bin.
5. **`test_dogfood_landing_evidence.py` fails**: the evidence file it checks lacks `Checksum: fleet-update.sh`.
6. **Copied helpers.** `_load` is defined in 75 test files. Merging them saves no run time and touches 75 files, so it
   was left; the skill says not to add another copy.

## Independent review

A fresh reviewer read the change: 0 critical, 0 high, 4 medium, 7 low. All 11 were fixed, among them receipts of
parallel runs that covered no file, and push-receipt checks that were skipped without saying so. The fixes themselves
had no second review. The recorded reviewer and the loop-governance server were not reachable, so there is no
governance record.

## Failures seen here that this change did not cause

16 tests fail in this container before and after. They appear to need a user other than root, macOS tools, cgroup v2,
network access or the full git history; that was not checked one by one, nor on a fleet host.

## Doing it again

```bash
python3 ~/.steadfaste-fleet/scripts/quality/test-suite-audit.py --repo . --out report.md
```

The steps are in the skill `writing-tests`, section "Periodic test review". Every suite run also checks that no new
file of tests is invisible to pytest.
