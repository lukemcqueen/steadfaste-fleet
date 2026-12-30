# Self-hosted CI runner

This repo's tests run on the fleet's non-production Linux boxes (esther;
moses is not set up) instead of the dev box. GitHub Actions sends the job; a
small runner on the box picks it up. A push is tested with the test files its
change needs; the full suite runs when the selector requires it and for the
newest main tip; pushes to main that wait collapse into the newest one (see "Targeted runs on the CI box" in
[`ci-branch-offload-plan.md`](ci-branch-offload-plan.md)).

## Parts

| Part | File |
|---|---|
| Installer (run by the operator with sudo) | `ops/scripts/install/install-ci-runner.sh` |
| Workflow | `.github/workflows/ci-self-hosted.yml` |
| What a job runs | `ops/scripts/ci-run-tests.sh` (`tests/test_ci_run_tests.py`) |
| Guards | `tests/test_ci_self_hosted_runner.py` |

## Install

On the box, esther first:

```bash
sudo bash ~/.steadfaste-fleet/scripts/install-ci-runner.sh install --repo OWNER/NAME --cpus 6 --memory 3G
```

The script asks for a registration token (hidden input). Get it from the
repository's Settings → Actions → Runners → New self-hosted runner; it is valid
for one hour. Suggested caps: esther `--cpus 6 --memory 3G`, moses
`--cpus 4 --memory 5G`. All runners on one box share the one cap.

Esther's cap was 3 CPUs until 2026-12-28 (operator decision). Its processor has 4
cores shown as 8, each about 2.7 times slower than a core of the dev host, so 3 CPUs
was about 1.5 cores and the suite took 30 minutes or more. The installer's default
is still 3: always pass `--cpus 6` on esther, or a re-run puts the old cap back. A
re-run keeps the registration (no token is asked for) and restarts the runner.

Remove everything:

```bash
sudo bash ~/.steadfaste-fleet/scripts/install-ci-runner.sh uninstall --repo OWNER/NAME --purge
```

One more repository on the same box: run `install` again with its `--repo`.

## Testing a commit before it lands

From an agent host, with the work committed:

```bash
bash ~/.steadfaste-fleet/scripts/ci-offload.sh
```

It pushes the commit to `ci/<agent>/<commit>`, waits for the box, prints the
counts and any failing tests, and deletes the branch. Exit status 0 only for a
finished, successful run of that exact commit with tests counted. `--no-wait`
returns after the push; `--result` reports later; `--full` asks for the full
suite. The other exit statuses are
listed at the top of `ops/scripts/ci-offload.sh`.

## What a job can and cannot do

The job runs as the system user `ci` inside a confined systemd service.

- It has no sudo, no login shell, no SSH key and no extra group (so no Docker).
- The system is read-only to it; `/home`, `/root` and `/run/user` are hidden.
  It can write only to `/var/lib/ci-runner` and a private `/tmp`.
- It cannot reach private, tailnet or link-local addresses, which is how the
  boxes reach each other. A private DNS resolver, if the box uses one, is the
  exception. Public addresses stay reachable (the job needs GitHub and PyPI).
- CPU and memory are capped by `ci.slice`; swap is off for it.
- Only the listed hosts are accepted. Production boxes are not listed.

## Who can run code on the runner

The repository is public, and a pull request can bring its own workflow file,
so the workflow files on `main` cannot be the guard. Two guards, in this order:

1. **The job gate (enforced on the box).** The runner runs a root-owned script
   before every job (`ACTIONS_RUNNER_HOOK_JOB_STARTED`, set in the unit).
   Unless the job is a push or a manual run on `main`, or on a branch under
   `ci/` (work pushed to be tested before it lands), of the one repository,
   the gate kills the process that runs the job (its parent, `Runner.Worker`).
   Failing the hook is not enough: the runner treats the hook as one more step
   (`Runner.Worker/JobExtension.cs`, release 2.339.1), so the job's
   `if: always()` steps would still run. The `ci` user cannot change the script
   or the unit. The installer asks the installed gate about a pull-request
   event (`--check`: answer only, kill nothing) and does not start the runner
   if it gets through.
2. **The workflow rules (enforced by the test, for `main`).** A workflow with a
   job that can land on the runner must: start only on a push to `main` or `ci/**`, or a
   manual run; hold a read-only token; reference no secret; pin every action to
   a commit. A job counts unless all its labels are GitHub-hosted ones.

## Not proven yet: do this on esther before trusting the gate

The kill is tested against a stand-in process, on macOS and on esther. It has
not been run against the real runner. After the first install, and before
relying on the gate, prove it once:

1. Push a branch whose workflow has `on: pull_request`, `runs-on: fleet-ci`,
   one step, and a second step with `if: always()`; both write a file under
   `/var/lib/ci-runner`.
2. Open a pull request from it. The job must end as failed with neither file
   written, and `journalctl -u ci-runner-<owner>-<name>` must show the refusal.
3. Record the run under `docs/evidence/`.

Until that record exists, set the fork-approval setting below before the
runner is registered, so no outside pull request reaches the runner at all.

## Not enforced: do these by hand

- **Fork approval.** In the repository's Settings → Actions → General, set
  "Require approval for all external contributors". The job gate is the guard;
  this setting is a second one in front of it, and it also stops a pull request
  from queueing jobs that the gate would then fail.
- **Runner online.** Nothing here alerts when a runner goes offline. A push
  then waits in the queue; the Actions page shows it.

## Known limits

- Services that listen on loopback on the box stay reachable by a job. The job
  gate limits jobs to code already on `main`, or pushed to a `ci/` branch by
  an account with write access.
- On a `ci/` branch the workflow file is whatever was pushed, so the workflow
  rules above do not cover those runs; only the box's own limits do. See
  [`ci-branch-offload-plan.md`](ci-branch-offload-plan.md).
- A refused job's actions are downloaded (not run) before the gate fails it.
- After the first, checksummed install the runner updates itself from GitHub.
  A new release could change how the hook is run; the gate kills its parent
  process whatever that process is called, but only a rerun of the proof above
  shows it still holds.
- A refused job shows at GitHub as failed with a lost worker, not with the
  gate's message; the message is in the unit's journal.
- `uninstall` does not deregister the runner at GitHub; it shows as Offline
  until removed there.
