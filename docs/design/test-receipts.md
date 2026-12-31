# Test receipts: gates read a record of a test run and run nothing

Operator request, 2026-12-24: sessions waited up to 30 minutes for a test slot and some then
stopped without running. One cause was that the gates ran tests themselves: every commit ran
the repo's test command, and a push or a close asked for a whole-suite run. With ten sessions
on one host that is a queue of full suites.

A test run now leaves a **receipt**. The commit, push and close gates read receipts; none of
them starts a test.

Before code review or re-review starts, Fleet's shared governance server requires a
passing receipt for the committed review range. Run `fleet-test.sh --review` to
execute a small applicable selection. Fleet reuses a passing receipt that tested
the same content, including a valid full receipt. A range with no configured
applicable tests requires no focused receipt. Plan review is a separate step.
Focused evidence authorizes a code review and leaves the full landing test
requirement in place.

## Parts

| Part | File | What it does |
|---|---|---|
| Selector | `ops/scripts/lib/test-select.py` | Says which test files a set of changed paths needs, or `full-required` |
| Runner | `ops/scripts/fleet-test.sh` | Runs what the selector says, through the lanes scheduler |
| Writer | `tests/plugins/fleet_pytest_progress.py` | Writes a receipt at the end of each pytest run |
| Validator | `ops/scripts/lib/test-receipt-check.py` | Says whether a receipt covers a range; holds the gate modes |
| Commit gate | `ops/scripts/precommit_test_discovery.py`, `ops/scripts/pre-commit-score` | Scores the staged tree from a receipt |
| Push gate | `ops/scripts/pre-push-pull` ("Test receipt gate") | Asks the validator about each pushed tip |
| Close gate | `mcp-servers/loop-gov-mcp.py` (`_test_receipt_gate`) | Asks the validator at `end_change` |

Receipts live in `<state>/test-receipts/<repo_slug>/`, one JSON file per run, so each repo on
the host has its own and any number of sessions in one repo can write at once. The rules for
"covers" are in the validator's module text and are not repeated here.

## What each gate does

**Commit.** The hook calls `test-receipt-check.py staged`. The staged tree is compared with
receipts by content:

- a passing run covers it: pass rate 100, measured;
- a run of this same content failed: the real pass rate of that run, measured;
- the change needs no test (nothing a test reads, or the repo has no test file): 100, measured;
- anything else: 100, marked **unmeasured**, with the reason printed and the command to run.

A commit is never refused for a missing receipt. Commits are local and cheap to redo; the
push and the close are where an untested change is stopped.

**Push and close.** Both call `test-receipt-check.py gate --gate push|close --base B --tip T`.
The base is the merge base with `origin/main` (push) or the cycle's push base (close). The
range needs a **full** run when it touches an always-review path
(`ops/scripts/lib/always-review-paths.txt`) or when the selector says `full-required`;
otherwise the selected test files must have run completely on this content.

Every call appends one line to `<state>/test-receipts/gate-log.jsonl` with the gate, mode,
repo, range, outcome (`covered`, `would-refuse`, `refused`, `waived`) and reason.

**Waiver.** A close whose note holds the line `Known limits: tests — <reason>` passes and is
logged as `waived` with the reason. There is no waiver for a push.

## Modes

`ENFORCE` in the validator holds one switch per gate. In **observe** mode the gate exits 0
whatever it finds, prints `[observe] no test receipt covers this range: …` and logs
`would-refuse`. In **enforce** mode an uncovered range exits 1 and the push or close is
refused with the reason and the command that produces a covering receipt.

Changing a switch is a reviewed change:
`tests/test_test_receipts.py::test_the_gates_ship_in_the_mode_the_design_says` pins the
shipped values and has to be edited with it. The current values are in that test, not here.

Why the two gates differ: a close refusal can be waived in the close note, so a wrong refusal
costs one logged line; that gate enforces. A push refusal has no waiver, so that gate stays in
observe mode until its log shows the refusals are right. The doctor (`Test receipt gates`) shows
each gate's mode and its decisions over 7 days, and warns once the push gate has logged
20 observe-mode decisions: read them, then enforce it or fix what they show.

## Failure behaviour

| Case | Commit | Push / close |
|---|---|---|
| Validator file missing | unmeasured, warned | skipped, nothing printed |
| Validator crashes or times out | unmeasured, warned | warning printed, not refused |
| Range cannot be resolved (bad base) | unmeasured | observe: reported; enforce: refused |
| No state directory | unmeasured | skipped |

A validator that cannot run does not refuse a push or a close: a broken checker must not
hold every session's lock. The doctor checks that the deployed validator runs.

## Which copy of the validator a gate uses

The push hook prefers the deployed copy (`~/.steadfaste-fleet/scripts/lib/`), then the fleet
checkout, then the pushed repo's own. A repo therefore cannot switch its gate off by editing
its copy. `end_change` uses the fleet repo's copy, then the deployed one.

## Other repos and non-pytest commands

The push gate runs in every repo that uses the fleet hooks. A repo with no test file needs
no receipt. A repo whose tests are not pytest records a run with
`test-receipt-check.py run -- <command>`; it counts as a full run only when the command is
the repo's own `ops/scripts/test-command.sh` with no arguments.

## Content the run saw outside the range

A run also sees content outside the range: every uncommitted file, and what the tested commit
changed since its base. When the tip does not hold such a file in the form the run saw (a
helper never committed, a fix left in the tree, a commit dropped or reverted after the run),
the receipt does not cover the range, unless the selector says no test reads that file. The
reason reads `the run saw uncommitted <path>` or `the run saw committed <path>`, then
`which the tip does not hold in that form`: commit the file, or run the tests again on the
tip with a clean tree. In a checkout that holds another session's uncommitted code, that
means a run in a clean worktree of the commit. A receipt with no recorded base, or whose base is the
tested commit itself (a main with no remote), is judged on every file that differs from the tip.

## Known limits

- A file that differs between the tested commit and the tip only because the base moved (it
  is not in the range and the tested commit did not change it) is not compared for a targeted
  run; the full run after landing is what catches that.
- A run started with pytest-xdist workers writes no receipt from the controller.
- The always-review list is the fleet repo's; another repo has that rule only if it carries
  its own `ops/scripts/lib/always-review-paths.txt`.
- The selector decides by file names in test text; a test that reaches code only through an
  import chain two files deep is covered by one hop, not more. Missed tests are recorded in
  `<state>/test-select/escapes.jsonl` when a later run fails on them.

## After landing

Sessions run the tests their change needs; nobody runs the full suite to push. The cross-check is a host job,
`agent-post-landing-suite.py` (every 10 minutes, declared in `ops/install/cron-manifest.yaml`):

- one full run per new `origin/main` tip, in its own worktree under `<state>/post-landing/`, never a session's
  checkout; pytest takes its long-lane slot like any other run;
- pushes that land during a run are covered by the next run, which tests the newest tip, so runs never queue;
- the tick returns in seconds (the run is detached), and prints only when main is red: one alert per red tip,
  delivered to the operator, plus one `issue_recorded` event in the governance DB;
- results: `<state>/post-landing/result.json`, `history.jsonl`, `evidence-<tip>.txt`. Nothing is written into the repo;
- a run that gives no verdict is `error`: not green, and not an alert. That covers a run stopped at the cap, a
  crash, an exit 0 that left no `measured:` line, and a worktree that does not hold exactly the tip's files (the
  suite is not started on one). The job runs such a tip again 30 minutes later, three runs at most;
- the time of every test in the newest run with a verdict is kept in `timings.xml`. `orch-weekly-test-audit.py`
  (Mondays 09:20, orchestrator hosts) reads it and reports to Telegram what got slower, was duplicated or never runs
  since the last audit; full report in `<state>/test-audit/report.md`. It runs no test and changes nothing;
- `FLEET_POST_LANDING_SUITE=off` in `agent.env` switches it off for a host.

The doctor reports it (`ops/scripts/manage/fleet_doctor/test_lanes.py`, full run only):

| Check | FAIL | WARN |
|---|---|---|
| Main suite after landing | newest result is red; job not deployed | no verdict; never ran; more than 20 commits, or more than 24 h and a commit, behind |
| Capped full runs | two or more long-lane jobs of THIS repo (or of no known repo) stopped at the cap in 24 h, or one job stopped in two separate runs; another repo's capped jobs only warn. A burst of caps that the same job (same label and repo) later finished within 80% of its cap is one cleared episode and does not fail: the ledger shows the suite fits. A finished run ends an episode, so cap, ran, cap, ran is two episodes and fails; rows that cannot be read never clear | one |
| Test receipt gates | validator or selector missing or not running; a deployed gate does not call it | |
| Private test slot pools | | a repo under the home directory still gates tests on its own load guard or pool |

The last check is a text heuristic over tracked files (it cannot prove a guard is live), so it warns and does
not fail.
