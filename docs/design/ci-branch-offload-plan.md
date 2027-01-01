# Plan: run pre-merge test suites on the CI box, not the dev box

Status: **proposal, not built.** Extends [`ci-self-hosted-runner.md`](ci-self-hosted-runner.md).

## Problem

The dev box (10 CPUs) runs many agent sessions at once. While this plan was
being written its load average read 93 to 99 (`uptime`, seen in the session,
not recorded anywhere). The full fleet suite is a half-hour job on a quiet
3-CPU box and competes there with every other repo's tests.

The CI runner on esther now gives a true result for `main`: 7,736 passed,
0 failed, 168 skipped in 31 minutes (run 51502402617). But it only tests what
has already landed. Everything before that still runs on the dev box.

## Goal

An agent can get a full-suite result for work that is **not on `main` yet**
without running the suite on the dev box.

## Not goals

- No runner on the three production servers. Nothing here touches them.
- No new access for the runner: same user, same caps, same network deny list.
- No change to what must pass before a push to `main`. The pre-push check
  (`fleet-dogfood.sh`) verifies the deployed state of *this* host; it cannot
  move to another box and this plan leaves it alone.
- No pull-request runs. The gate keeps refusing them.

## What moves and what stays

| Load on the dev box | After this plan |
|---|---|
| Full suite run by an agent before committing | Runs on esther |
| Targeted tests for the files being edited | Stays local (seconds to a few minutes) |
| Commit hook checks | Stays local |
| Pre-push check, about 7 minutes, twice per push | Stays local (see Not goals) |

So this removes the longest job, not all of the load. A session working in
`steadfaste-fleet-wt-test-lanes` is changing how local test runs queue
(`heavy-slot.py`, `pytest.ini`, `fleet-dogfood.sh`). That work covers the rows
that stay local; this plan covers the row that moves. The two must agree on one
sentence in `AGENTS.md` and the `change-test-loop` skill; see step 5.

## Design

### 1. A branch namespace the runner accepts: `ci/<agent>/<slug>`

An agent pushes its commits to `refs/heads/ci/<agent>/<slug>` in the same
repository. That is a `push` event, which the runner already handles.

The root-owned job gate on the box today accepts exactly one ref,
`refs/heads/main`. It would accept two patterns:

- `refs/heads/main`
- `refs/heads/ci/*` (anything under the `ci/` prefix, at least one character)

Everything else is refused as now: other branches, tags, pull requests, other
repositories, other events.

**Why this does not widen who can run code on the box.** A `push` event on a
branch of this repository can only be made by an account with write access.
That is the same set of accounts that can push to `main` today. A fork cannot
create a branch here; its pull request arrives as a `pull_request` event, which
the gate refuses whatever the branch is called.

**What it does weaken, stated plainly.** The second guard in the runner design
is a test that checks the workflow file on `main` (read-only token, no secrets,
pinned actions). On a `ci/*` branch the workflow file is whatever the pusher
committed, so that test does not protect those runs. What still holds there is
the box itself: no secrets on it, no route to the tailnet or private ranges,
CPU and memory caps, a user with no shell and no sudo. A `ci/*` run can do no
more than a `main` run by a careless committer could.

Three things the box does not settle, and what each rests on:

- **Token permissions.** A workflow on a `ci/*` branch can ask for a write
  token. The pusher already has write access, so this gives them nothing new;
  it does mean the code under test could hold a write token for that run.
- **Repository secrets.** A workflow on a `ci/*` branch can name any Actions
  secret the repository holds. This plan relies on the repository holding
  none. Step 1 records the count; a test cannot see it, so it joins the
  "do these by hand" list.
- **Leftovers between jobs.** The checkout step cleans the work folder, but
  the runner user's home and tool folders persist. A `ci/*` run could leave
  something that changes a later `main` result. It cannot change what lands
  on `main`, only what the box reports about it. Not prevented in this plan.

### 2. Workflow

- `on.push.branches` gains `ci/**`.
- Concurrency is already grouped per branch, so a `ci/*` run never cancels a
  `main` run and the reverse. A newer push to the same `ci/*` branch cancels
  the older run, which is what an agent wants.
- `continue-on-error: true` is removed. The suite is green now, so the run's
  own status becomes the answer. Until this is done every run says "success"
  and the helper below has to read the log.

### 3. One command for agents: `ops/scripts/ci-offload.sh`

```
ci-offload.sh            # push HEAD, wait, report
ci-offload.sh --no-wait  # push and print the run's address
ci-offload.sh --result   # report on the last run for this branch
```

It does four things:

1. Refuses if the working tree has uncommitted changes (the box tests commits).
2. Pushes `HEAD` to `ci/<agent>/<slug>`, where `<agent>` is `AGENT_NAME` and
   `<slug>` is the current governance task id.
3. Waits for the run and prints one line (passed / failed / skipped counts)
   plus the failing test ids. Exit status 0 only when all of these hold: the
   run is for the exact commit pushed, it completed with conclusion `success`,
   and a passed count above zero was read from its log. Anything else is not a
   pass and says which: failed tests, cancelled (a newer push to the same
   branch does this), refused by the gate, timed out, or no tests collected.
4. Deletes the `ci/*` branch once its run has finished. After `--no-wait` the
   helper has already exited, so `--result` does the delete when it finds the
   run finished.

It uses `gh` with the agent's existing login. It stores no token.

### 4. Capacity

One run at a time on esther, 3 CPUs, about 31 minutes per full suite: roughly
two results an hour, shared between `main` and every agent. Runs queue; they do
not overload the box, because the cap is on the service, not per job.

Two ways to get more, in the order I would take them:

- **moses as a second runner** (already planned, `--cpus 4 --memory 5G`):
  doubles throughput with no new design.
- **Targeted runs on `ci/*`**: the helper passes a list of test files and the
  workflow runs only those on a `ci/*` branch. Minutes instead of half an hour.
  Left out of the first version: it needs a way to carry the list in the push,
  and a rule for when a targeted run is enough.

Memory: an earlier full run peaked at 2.5 GB of esther's 3 GB cap (read from
`systemctl status` during that run, not recorded anywhere). Not a
problem with one job at a time; it would be with two.

### 5. The rule agents follow

One sentence in `AGENTS.md` and the `change-test-loop` skill:

> Run the tests for the files you changed locally. For the full suite, use
> `ci-offload.sh`; do not run the full suite on the dev box.

Not enforced by a gate in the first version. See Open decisions.

## Steps, each with its own proof

| # | Step | Who | Proof it worked |
|---|---|---|---|
| 0 | Prove the existing gate on esther: open a test pull request and see it refused. Still unproven from the runner build. | operator opens the PR; agent reads the journal | Journal line "ci job gate: refused (event pull_request)" and no test step ran |
| 1 | Find out what the push hook does for a branch that is not `main` (review receipt, pre-push check). Record how many Actions secrets the repository holds. | agent, read-only plus one trial push of a doc-only commit | Written result. If the hook runs the 7-minute check for `ci/*`, or the repository holds any secret, stop and bring the choice to the operator |
| 2 | Installer: gate takes `main` and `ci/*`. Tests first, with known-bad cases: `refs/heads/cix`, `refs/heads/ci/` (empty), `refs/tags/ci/x`, `refs/pull/1/merge`, a `pull_request` event on a `ci/x` ref. | agent | New cases in `tests/test_ci_self_hosted_runner.py` fail before, pass after |
| 3 | Re-run the installer on esther to replace the gate. Both probe commits carry a workflow file whose trigger names their own branch; without that no job reaches the runner and "nothing ran" would look like "refused". | operator (root); agent pushes the probes | Installer's own `--check` probes pass; the `ci/probe` job runs its test step; for the `probe` branch the journal shows "ci job gate: refused (ref refs/heads/probe)" |
| 4 | Workflow: add `ci/**`, drop `continue-on-error`. | agent | A deliberately failing commit on `ci/probe` shows the run as failed |
| 5 | `ci-offload.sh` with tests: dirty tree refused; exit 0 only for a completed, successful run of the pushed commit with tests counted; non-zero for failed, cancelled, gate-refused, timed-out and nothing-collected runs; branch deleted afterwards, also by `--result` after `--no-wait`. Add the rule sentence; agree its wording with the test-lanes session. | agent | Tests pass; one real round trip from the dev box |
| 6 | moses as second runner. | operator (root), agent prepares | Two runs in progress at once |

Steps 2 to 5 are one governed change each. Step 3 is the only root step for
esther; step 6 is the same script on moses.

## Results so far (2026-12-24)

**Step 1, push hook: done.** Read from `ops/scripts/pre-push-pull`:

- The "behind the remote" check is the only part scoped to `main`.
- The lock or review-receipt check, the always-review receipt gate, the doctor
  and the mandatory pre-push check apply to **every** ref pushed from this
  repository. The pre-push check runs when the pushed range holds any file
  that is not documentation.
- Seen once: pushing a branch that holds no new commits (`gate-probe`, at the
  commit `main` was on) ran none of them and finished in seconds.

So a `ci/*` push of real work would run the 7-minute pre-push check on the dev
box each time. Open decision 2 is a real decision, not a maybe.

**Step 1, secrets: not answered.** The agent's GitHub token is refused when it
asks for the list of Actions secrets and variables (HTTP 403). The repository
has no environments. The operator reads the count in the repository settings.

**Step 0, gate proof: waiting on the operator.** The agent's token is also
refused when it starts a manual run (HTTP 403). The branch `gate-probe` exists
for this. A manual run of the workflow on that branch reaches the runner with
the ref `refs/heads/gate-probe`, which the gate must refuse. This proves the
refusal and the kill on the real box. It goes through the ref check, not the
event check; the event check stays covered by the installer's `--check` probe
only. The runner's journal on esther is readable over SSH for the proof line.

**Steps 2 and 4, gate and workflow: built.** The installer
writes a gate that takes `refs/heads/main` and `refs/heads/ci/<name>`, and
probes both plus three refusals before it starts the runner. The workflow
starts on `ci/**` and no longer reports a failed suite as a pass. The suite
was fully green on the box when that changed (run 51502402617: 7,736 passed,
0 failed), so a red run from here on is a real failure.

**Step 3, new gate on esther: installed 14:31 KST.** The operator ran the
installer again; it kept the registration and its five probes passed. Read
back from the box afterwards, the root-owned gate answers in its answer-only
mode: `refs/heads/main` and `refs/heads/ci/x` pass, `refs/heads/ci-x` and
`refs/heads/gate-probe` are refused. Two things the run showed:

- Running the installer restarts the runner, which ends the job in progress
  as failed (run 51516018255 on `fd9b24dae` is red for that reason, not for a
  test). Run it when the box is idle.
- A `ci/` branch pushed at a commit `main` already has starts nothing: with
  no new commit there are no changed paths, so the workflow's path filter
  skips the push. The helper (step 5) must only ever push a branch that has a
  commit of its own, and must treat "no run appeared" as a failure, not a pass.

**First `ci/` round trip: passed.** Branch `ci/titus/gate-probe`, holding one
commit not yet on `main` (`74fbc8b35`), was taken by the runner at 14:48 KST
and finished at 15:21 KST: run 51518983658, 7,759 passed, 168 skipped, 0
failed, 32m55s. The commit was pushed to `main` only after that.

**Step 5, the helper: built.** `ops/scripts/ci-offload.sh`, deployed as
`~/.steadfaste-fleet/scripts/ci-offload.sh`. Where it differs from section 3:

- The branch is `ci/<agent>/<first 12 characters of the commit id>` unless
  `--name` is given. A script cannot see which governance task its caller
  holds, and a name made from the commit lets `--result` find the branch again
  with no state kept anywhere.
- It refuses a commit `main` already has, since that starts no run.
- Each outcome has its own exit status (listed at the top of the script):
  1 failed, 3 cancelled, 4 refused by the gate, 5 timed out, 6 success with no
  passed count read, 7 no run started, 8 run is for another commit, 9
  `--result` asked before the run finished, 10 the remote or GitHub could not
  be reached, so nothing is known (with `--result`, and after a push when the
  last look for its run got no answer; the branch is then kept).
- Trying the same commit again starts a new run: runs listed before the push
  are never read as its result.
- The branch is deleted only while it still holds the commit that call tested,
  so a second commit pushed under the same `--name` keeps its branch.
- A run marked success whose log shows failed tests is a fail.
- If the branch cannot be deleted (the push hook can refuse a delete when the
  doctor fails), it says so and names the command; the result is unchanged.

`tests/test_ci_offload.py` drives every one of those outcomes against a real
git repository with a local remote and a stand-in `gh`. What the tests cannot
show is that the real `gh` answers in the shape the stand-in gives; a real
round trip with the helper covers that.

Real use so far (2026-12-24, dev box to esther):

- Push refused twice by this box's push hook before anything was sent (exit
  2): once because the governance cycle for the change was still open, once
  because the deploy check had not been run. Both are the hook working; the
  helper is run on a commit whose cycle is closed.
- 16:50 KST, commit `c22d81cfd`: pushed, then **exit 7, no run started**, and
  the branch was deleted. Cause: the push hook's check took 15 minutes, and in
  that time another session pushed `main` with the same commit, so the `ci/`
  branch had nothing new and GitHub started no run. The helper checks this
  before pushing but cannot hold `main` still while the hook runs. The answer
  was right (not a pass); the message does not name this cause.
- 16:52 KST, commit `376080f3c`: `--no-wait` pushed `ci/titus/376080f3ce8b` and
  found run 51539887491 with the real `gh`. At 17:45 KST
  `--result --name 376080f3ce8b` read it back: **exit 1, "FAIL: 7851 passed, 3
  failed, 0 errors, 168 skipped"**, the same counts as the run's own log
  (46m44s on esther). So the whole path works against the real runner and the
  real `gh`; a green run read back through the helper has not happened yet.
- One of the three failures came from the helper's own change: the new deploy
  line made the register count 463 and `docs/deploy-registry-pattern.md` still
  said 462. Fixed in the next commit. The other two
  (`test_gateway_names.py::test_the_job_file_is_written_when_no_old_name_is_installed`,
  `test_loop_gov_classify.py::test_cli_is_fast_enough` at 167 ms against 150 ms)
  are not from this work and are not looked into here.
- Found in that use and fixed: after `--no-wait` the helper said to run a bare
  `--result`, which names the branch after the current commit and so finds
  nothing once `main` has moved. It now prints `--result --name <name>`.
- The branch delete at the end was refused by this box's push hook (the
  deployed helper was out of step with the edited source), so the helper said
  "delete it by hand" and kept its answer. A push hook that runs the deploy
  check on every `ci/` push and delete is the cost recorded under decision 2.

**Decision 2 and the rule: done (operator said yes to both, 2026-12-24).** A push
whose every ref is `refs/heads/ci/<something>` skips the push hook's doctor and
mandatory dogfood; the lock or receipt, the always-review receipt gate and the
leak checks still run (`ops/scripts/pre-push-pull`, block `ci-only-push`;
`tests/test_pre_push_ci_only.py`). So a change to an always-review path can be
offloaded only after its review has closed. The rule is in `AGENTS.md` (Heavy
Jobs Share the Host) and the `change-test-loop` skill; no gate enforces it.

Proved on the real runner (2026-12-24, commit `64ab321f1`): `ci-offload.sh
--no-wait` pushed `ci/titus/64ab321f18b9` in 16 s with the hook printing "ci/
branches only … skipped", while two other pushes were waiting for the deploy
slot. `--result` read the run back as exit 1: 7963 passed, 1 failed, 168
skipped, and deleted the branch. The one failure was a real defect on every
host (`tests/test_gateway_names.py` did not lift `_install_over` with
`copy_file`), fixed in the same change as this note. A green run read back
through the helper has still not been seen.

Still to prove on the real runner: a refused job being killed. The agent's
token cannot start a manual run, so that takes either the operator's manual
run on `gate-probe` or a probe branch whose own workflow file names it.

## Checks that stay in the repo

- Gate accepts and refuses the right refs (step 2), run on every commit that
  touches the installer and on every CI run.
- Workflow rules test extended: a job that can land on the runner may start
  only on `main` or `ci/**`.
- `ci-offload.sh` tests (step 5).

Not enforced: the rule in section 5; the repository settings in the runner
design's "do these by hand" list, which this plan relies on unchanged.

## Risks and limits

- **Work becomes public earlier.** The repository is public, so a `ci/*`
  branch is public the moment it is pushed. Commits already pass the PII guard
  at commit time, and the same content would reach `main` anyway, but
  unfinished work is visible sooner. Deleting the branch does not unpublish it.
- **`main` results arrive later** when agents queue runs ahead of it. A `main`
  push waits behind the run in progress plus whatever is queued; a newer push
  to main replaces one that still waits.
- **168 tests do not run on the box** (need a deployed fleet, Hermes or node).
  A green run on esther is not proof for those; they still run on agent hosts.
- **A half-hour wait per result.** Fine for a final check before landing, poor
  for iterating. Fixed 2026-12-28: see "Targeted runs on the CI box" below.
- **Stale branches** if the helper is killed before it deletes its branch, or
  `--no-wait` is never followed by `--result`. A
  sweep for `ci/*` branches older than a day belongs in the helper's
  `--result` path or a scheduled job; not designed here.

## Targeted runs on the CI box (2026-12-28)

Every run was the full suite (47 min on esther, one at a time), so a result
could wait an hour behind other runs. Now:

- `ops/scripts/ci-run-tests.sh` is what both jobs of the workflow run. In
  `auto` mode it asks `ops/scripts/lib/test-select.py` (the selector
  `fleet-test.sh` uses on agent hosts) which test files the change needs and
  runs exactly those. It runs the full suite when the selector says
  `full-required`, when there is nothing to compare with, and in `full` mode.
  A selector that fails or answers unreadably is exit 2, never "nothing to run".
- **`ci/` branch:** compared with `origin/main`, so everything the branch adds
  is selected. `ci-offload.sh --full` pushes `ci/<agent>/<name>.full`, which
  the workflow runs in full. A manual run is also full.
- **main:** the box tests the newest commit only. Job `test` checks out the tip
  of main when it starts and compares it with the last commit whose tests gave
  an answer (pass or fail). That commit is in a record beside the checkout
  (`main-tested`; `main-tested.full` for the full suite). Pushes that wait
  collapse into the newest one; a run that has started finishes. A run that was
  stopped or crashed records nothing, so its change stays in the next range.
  No usable record, or the recorded commit failed: the full suite runs, because
  the tests a later change selects need not include the one that failed. A run
  whose commit is already recorded repeats the recorded result without testing;
  a re-run or a manual run tests again.
- **Full suite:** job `full`, started only when job `test` asks for it, so it
  queues behind the small runs already waiting. On main it runs for each newest
  tip the full suite has not answered for.
- **Limits:** GitHub has no priorities, so a small run pushed after a full run
  has queued waits for it (only a second runner changes that). The run listed
  for one commit can show the result of a newer one; its log names the commit
  tested. After a failed test job on main the full suite is skipped for that
  commit, and the next push gets it. A job of a `ci/` branch runs as the same
  user and could alter the record (the trust boundary under "Risks" above).
- **Merged work rides along (2026-12-30):** when the selector or `--full` asks
  for the full suite, `ci-offload.sh` sends the commit merged with everything
  already on main, here or on origin (`full-run-queue.py gather`), and names the
  `land/<time>` branch to land. `--alone` sends the commit itself.
- `ci-offload.sh` prints which kind ran. Exit 12: the run succeeded but the
  selector found no test for the change (not a pass).

Limits:

- A defect the selection misses is found by the full suite on main (job `full`) or the dev host's
  post-landing suite, after landing, not before. Escapes are not recorded on
  the CI box (`escapes.jsonl` is written by `fleet-test.sh` on agent hosts).
- One runner: a `ci/` run pushed while a full suite is running or already
  queued waits for it (up to 47 min). GitHub has no job priorities; only a
  second runner would remove that wait. The full suite on main is kept because
  it is the only full run on Linux; the dev host's post-landing suite runs on
  macOS.
- When main is pushed more often than a full run takes, a full run that has
  started finishes, and the next one tests the newest waiting tip. Tips in
  between get no run of their own; their changes are in the next one.
- A force-push to main, or a first push, has no usable "before": the run is
  compared with `origin/main`, which is the pushed commit itself, so it is a
  full run.

Checks: `tests/test_ci_run_tests.py` (the script, with a failing pytest and
nine unreadable selector answers as known-bad cases),
`tests/test_ci_self_hosted_runner.py` (job layout, the `full` output,
waiting pushes to main collapse, a started run finishes), `tests/test_ci_offload.py` (`--full`, the kind line, exit 12).

## Open decisions for the operator

1. **Accept that `ci/*` runs are guarded by the box alone**, not by the
   workflow-rules test (section 1)? Recommended: yes. The alternative is to
   run only the workflow file from `main` against the pushed commit, which
   needs a manual run with an input and a second gate rule.
2. **The push hook runs the pre-push check for `ci/*` branches too** (step 1
   confirmed it). Exempting `ci/*` means changing an enforcement file.
   Recommended: exempt it, since nothing lands on `main` from that push, but it
   is your call. Without the exemption each offload costs 7 minutes of dev-box
   work instead of 30.
   **Decided 2026-12-24: exempt it** (operator, in the session that built the
   helper: "then yes, fix both"). Scope as built: the doctor and the mandatory
   dogfood only, and only when every ref of the push is under
   `refs/heads/ci/`. See "Real use so far".
3. **Should the rule in section 5 become a gate later**, for example the local
   test limiter refusing a full-suite run when the CI box is reachable?
   Recommended: not yet; see whether agents follow the sentence first.
4. **moses now or later?** Recommended: after one week on esther alone, with
   the queue lengths from that week.

## Release candidates for shared repositories

When `fleet.autoland` is enabled, closing a branch queues its reviewed commit and starts a repository release worker. The worker owns the repository landing lock even while other sessions keep editing. A second worker waits for that lock and reads the queue after taking over. Source-branch close requires focused test evidence and review, then delegates release testing to the worker. The periodic sweep restarts work left pending by an interrupted worker.

The worker publishes the consolidated SHA to a create-only `ci/fleet-landing/<sha>` ref on `origin`. A full run on a supported external CI workflow uses the `.full` suffix and follows that same run. Keep this namespace out of deployments, release triggers and automatic merges when enabling landing in another repo. Publication still runs the normal Git hooks.

After publication, Fleet checks the exact range it would promote. It reuses applicable receipts and otherwise selects targeted tests or the full suite based on the changed paths and outstanding deployment evidence. Fleet’s own staging ref skips hosted tests because its deployment needs a locally verifiable receipt. Before promotion the worker rechecks the remote base, exact commit, and any required whole-deployment review coverage. A failed test or missing deployment review leaves the candidate published and `main` untouched.
