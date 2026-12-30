"""Guards for the self-hosted CI runner: the workflow rules and the installer.

Two subjects, both in this repo:

1. WORKFLOWS (.github/workflows/*.yml). This repository is public, so a workflow
   that can put a job on a self-hosted runner must never be startable by a pull
   request, must hold a read-only token, must reference no secret and must pin
   every action to a commit. A job counts as self-hosted unless every label it
   asks for is a known GitHub-hosted one. This check covers the workflows on
   main only: a pull request can bring its own workflow file, and what stops
   that one is the job gate on the runner (below). `workflow_violations` is the checker; the known-bad
   fixtures below prove each rule can fail, and the repo's own workflows must
   come back clean.

2. THE INSTALLER (ops/scripts/install/install-ci-runner.sh). Only its
   unprivileged modes are driven here (`render`, `check-host`, `verify-tarball`
   and the argument checks), so the test runs on any host and changes nothing.
   `render` also writes the job gate, the script the runner runs before every
   job; it is executed here against allowed and refused events.

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_ci_self_hosted_runner.py -q
"""
from __future__ import annotations

import hashlib
import os
import pwd
import re
import signal
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
SELF_HOSTED_WORKFLOW = WORKFLOWS / "ci-self-hosted.yml"
INSTALLER = REPO / "ops" / "scripts" / "install" / "install-ci-runner.sh"
RUN_TESTS = REPO / "ops" / "scripts" / "ci-run-tests.sh"
UPDATE_SH = REPO / "ops" / "scripts" / "fleet-update.sh"

ALLOWED_TRIGGERS = {"push", "workflow_dispatch"}
READ_ONLY = {"read", "none"}
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
GITHUB_HOSTED = re.compile(r"^(ubuntu|windows|macos)-(latest|[0-9]+(\.[0-9]+)?)(-arm|-xlarge|-large)?$")
SECRETS_WORD = re.compile(r"\bsecrets\b")


# ── the workflow checker ────────────────────────────────────────────────────
def _triggers(doc: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {name: None for name in on}
    return dict(on or {})


def _self_hosted(job: dict) -> bool:
    """True unless every label is a known GitHub-hosted one.

    GitHub matches a job to a runner by labels alone, so `runs-on: fleet-ci`
    reaches the fleet runner without the word self-hosted. An expression, a
    runner group, or a job with no `runs-on` (a reusable workflow) is unknown,
    and unknown counts as self-hosted.
    """
    runs_on = job.get("runs-on")
    if isinstance(runs_on, dict):
        if runs_on.get("group"):
            return True
        runs_on = runs_on.get("labels")
    labels = [runs_on] if isinstance(runs_on, str) else list(runs_on or [])
    return not labels or not all(GITHUB_HOSTED.match(str(label)) for label in labels)


def _uses(job: dict) -> list[str]:
    found = [job["uses"]] if "uses" in job else []
    found += [step["uses"] for step in job.get("steps", []) if "uses" in step]
    return found


ALLOWED_PUSH_BRANCHES = {"main", "ci/**"}


def workflow_violations(text: str) -> list[str]:
    """Rule ids broken by one workflow file; empty when it has no self-hosted job."""
    doc = yaml.safe_load(text) or {}
    jobs = doc.get("jobs") or {}
    hosted_here = {name: job for name, job in jobs.items() if _self_hosted(job)}
    if not hosted_here:
        return []
    out: list[str] = []
    triggers = _triggers(doc)
    for name in sorted(set(triggers) - ALLOWED_TRIGGERS):
        out.append(f"trigger:{name}")
    if "push" in triggers:
        # The job gate on the box takes main and ci/<anything>; a workflow may name no other branch.
        branches = (triggers["push"] or {}).get("branches")
        if not isinstance(branches, list) or not branches or not set(branches) <= ALLOWED_PUSH_BRANCHES:
            out.append("push-branches")
    # Any use of the secrets context or a `secrets:` key, in any spelling; comments do not count.
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    if SECRETS_WORD.search(code):
        out.append("secrets")
    for name, job in sorted(hosted_here.items()):
        perms = job.get("permissions", doc.get("permissions"))
        if not isinstance(perms, dict) or not set(perms.values()) <= READ_ONLY:
            out.append(f"permissions:{name}")
    for job in jobs.values():
        for ref in _uses(job):
            if not PINNED.match(ref):
                out.append(f"unpinned:{ref}")
    return out


GOOD = """
on:
  push:
    branches: [main]
  workflow_dispatch:
permissions:
  contents: read
jobs:
  t:
    runs-on: [self-hosted, linux, fleet-ci]
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
      - run: echo ok
"""

BAD = {
    "trigger:pull_request": GOOD.replace("  workflow_dispatch:", "  pull_request:"),
    "trigger:pull_request_target": GOOD.replace("  workflow_dispatch:", "  pull_request_target:"),
    "trigger:issue_comment": GOOD.replace("  workflow_dispatch:", "  issue_comment:"),
    "push-branches": GOOD.replace("    branches: [main]\n", ""),
    "push-branches ": GOOD.replace("branches: [main]", "branches: [main, 'feature/**']"),
    "push-branches  ": GOOD.replace("branches: [main]", "branches: ['**']"),
    "push-branches   ": GOOD.replace("branches: [main]", "branches: [main, 'ci*']"),
    "push-branches    ": GOOD.replace("branches: [main]", "branches: []"),
    "permissions:t": GOOD.replace("permissions:\n  contents: read\n", ""),
    "permissions:t ": GOOD.replace("contents: read", "contents: write"),
    "secrets": GOOD.replace("echo ok", "echo ${{ secrets.TOKEN }}"),
    "secrets ": GOOD.replace("echo ok", "echo ${{ secrets['TOKEN'] }}"),
    "secrets  ": GOOD.replace("echo ok", "echo ${{ toJSON(secrets) }}"),
    "secrets   ": GOOD.replace("      - run: echo ok", "      - run: echo ok\n    secrets: inherit"),
    "unpinned:actions/checkout@v4": GOOD.replace("11d5960a326750d5838078e36cf38b85af677262", "v4"),
}


def test_good_fixture_is_clean():
    assert workflow_violations(GOOD) == []


@pytest.mark.parametrize("rule", sorted(BAD))
def test_each_rule_can_fail(rule):
    assert rule.strip() in workflow_violations(BAD[rule])


def test_a_push_to_a_ci_branch_may_start_a_self_hosted_job():
    assert workflow_violations(GOOD.replace("branches: [main]", "branches: [main, 'ci/**']")) == []


def test_pull_request_is_fine_on_github_hosted_jobs():
    hosted = GOOD.replace("[self-hosted, linux, fleet-ci]", "ubuntu-latest").replace(
        "  workflow_dispatch:", "  pull_request:")
    assert workflow_violations(hosted) == []


def test_a_comment_that_mentions_secrets_is_not_a_violation():
    assert workflow_violations(GOOD + "# holds no secrets\n") == []


@pytest.mark.parametrize("label", ["ubuntu-latest", "ubuntu-24.04", "ubuntu-24.04-arm", "macos-14", "windows-latest"])
def test_github_hosted_labels_are_recognised(label):
    assert not _self_hosted({"runs-on": label})
    assert not _self_hosted({"runs-on": [label]})


def test_a_reusable_workflow_job_counts_as_self_hosted():
    assert _self_hosted({"uses": "owner/repo/.github/workflows/x.yml@main"})


@pytest.mark.parametrize("runs_on", [
    "self-hosted",
    "fleet-ci",
    "[linux, fleet-ci]",
    "[linux, x64]",
    "[ubuntu-latest, fleet-ci]",
    "ubuntu-latest-mine",
    "${{ matrix.os }}",
    "{group: fleet}",
    "{labels: [self-hosted]}",
])
def test_every_self_hosted_spelling_is_detected(runs_on):
    text = GOOD.replace("[self-hosted, linux, fleet-ci]", runs_on).replace(
        "  workflow_dispatch:", "  pull_request:")
    assert "trigger:pull_request" in workflow_violations(text)


def test_repo_workflows_are_clean():
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files, "no workflow files found"
    broken = {f.name: workflow_violations(f.read_text()) for f in files}
    assert {name: v for name, v in broken.items() if v} == {}


def test_the_self_hosted_workflow_is_seen_by_the_checker():
    # Positive control: the scan above is not clean merely because nothing matched.
    doc = yaml.safe_load(SELF_HOSTED_WORKFLOW.read_text())
    assert [name for name, job in doc["jobs"].items() if _self_hosted(job)] == ["test", "full"]
    for name in ("test", "full"):
        assert "fleet-ci" in doc["jobs"][name]["runs-on"]


# ── the installer ───────────────────────────────────────────────────────────
def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True, timeout=60)


def directives(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            out.setdefault(key, []).append(value)
    return out


def render(tmp_path: Path, *extra: str) -> tuple[dict, dict]:
    resolv = tmp_path / "resolv.conf"
    if not resolv.exists():
        resolv.write_text("nameserver 127.0.0.53\n")
    out = tmp_path / "units"
    res = run("render", "--repo", "Example/Some.Repo", "--out", str(out),
              "--resolv-conf", str(resolv), *extra)
    assert res.returncode == 0, res.stderr
    assert sorted(p.name for p in out.iterdir()) == [
        "ci-runner-example-some.repo.service", "ci.slice", "job-gate-example-some.repo.sh"]
    return directives(out / "ci.slice"), directives(out / "ci-runner-example-some.repo.service")


def test_render_caps_the_slice(tmp_path):
    slice_, _ = render(tmp_path, "--cpus", "4", "--memory", "5G")
    assert slice_["CPUQuota"] == ["400%"]
    assert slice_["MemoryMax"] == ["5G"]
    assert slice_["MemorySwapMax"] == ["0"]


def test_render_default_caps_are_the_small_host_values(tmp_path):
    slice_, _ = render(tmp_path)
    assert slice_["CPUQuota"] == ["300%"]
    assert slice_["MemoryMax"] == ["3G"]


def test_render_service_runs_unprivileged_and_confined(tmp_path):
    _, svc = render(tmp_path)
    home = "/var/lib/ci-runner"
    assert svc["User"] == ["ci"] and svc["Group"] == ["ci"]
    assert svc["Slice"] == ["ci.slice"]
    assert svc["ExecStart"] == [f"{home}/example-some.repo/runner/run.sh"]
    assert svc["ReadWritePaths"] == [home]
    for key in ("NoNewPrivileges", "ProtectHome", "PrivateTmp", "PrivateDevices", "RestrictSUIDSGID"):
        assert svc[key] == ["yes"], key
    assert svc["ProtectSystem"] == ["strict"]
    assert svc["CapabilityBoundingSet"] == [""]
    assert svc["OOMPolicy"] == ["continue"]
    assert "-/run/docker.sock" in svc["InaccessiblePaths"][0].split()
    denied = svc["IPAddressDeny"][0].split()
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "fc00::/7"):
        assert net in denied, net
    assert "IPAddressAllow" not in svc


def gate(tmp_path: Path, **env: str) -> subprocess.CompletedProcess:
    script = tmp_path / "units" / "job-gate-example-some.repo.sh"
    if not script.exists():
        render(tmp_path)
    # --check: answer only. Without it a refusal kills the gate's parent process (see below).
    return subprocess.run(["sh", str(script), "--check"], capture_output=True, text=True, timeout=30,
                          env={"PATH": os.environ["PATH"], **env})


PUSH = {"GITHUB_REPOSITORY": "Example/Some.Repo", "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}


def test_service_points_the_runner_at_the_job_gate(tmp_path):
    _, svc = render(tmp_path)
    assert "ACTIONS_RUNNER_HOOK_JOB_STARTED=/usr/local/lib/ci-runner/job-gate-example-some.repo.sh" in svc["Environment"]
    # The gate must live where the ci user cannot write.
    assert not "/usr/local/lib/ci-runner".startswith(svc["ReadWritePaths"][0])


def test_job_gate_lets_a_push_and_a_manual_run_on_main_through(tmp_path):
    assert gate(tmp_path, **PUSH).returncode == 0
    assert gate(tmp_path, **{**PUSH, "GITHUB_EVENT_NAME": "workflow_dispatch"}).returncode == 0
    assert gate(tmp_path, **{**PUSH, "GITHUB_REPOSITORY": "example/some.repo"}).returncode == 0


@pytest.mark.parametrize("change", [
    {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"},
    {"GITHUB_EVENT_NAME": "pull_request"},
    {"GITHUB_EVENT_NAME": "pull_request_target"},
    {"GITHUB_EVENT_NAME": "issue_comment"},
    {"GITHUB_EVENT_NAME": ""},
    {"GITHUB_REF": "refs/heads/feature"},
    {"GITHUB_REF": "refs/heads/main2"},
    {"GITHUB_REF": "refs/tags/main"},
    # Only refs/heads/ci/<something> is the second accepted ref; each of these is near it.
    {"GITHUB_REF": "refs/heads/ci"},
    {"GITHUB_REF": "refs/heads/ci/"},
    {"GITHUB_REF": "refs/heads/cix"},
    {"GITHUB_REF": "refs/heads/ci-x"},
    {"GITHUB_REF": "refs/heads/xci/y"},
    {"GITHUB_REF": "refs/heads/feature/ci/x"},
    {"GITHUB_REF": "refs/tags/ci/x"},
    {"GITHUB_REF": "refs/pull/ci/x"},
    {"GITHUB_REF": "ci/x"},
    {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/heads/ci/x"},
    {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_REF": "refs/heads/ci/x"},
    {"GITHUB_REPOSITORY": "someone/fork", "GITHUB_REF": "refs/heads/ci/x"},
    {"GITHUB_REPOSITORY": "someone/fork"},
    {"GITHUB_REPOSITORY": ""},
])
def test_job_gate_refuses_everything_else(change, tmp_path):
    res = gate(tmp_path, **{**PUSH, **change})
    assert res.returncode == 1
    assert "refused" in res.stderr


@pytest.mark.parametrize("ref", ["refs/heads/ci/x", "refs/heads/ci/titus/some-task", "refs/heads/ci/a.b_c-d"])
def test_job_gate_lets_a_push_and_a_manual_run_on_a_ci_branch_through(ref, tmp_path):
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": ref}).returncode == 0
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": ref, "GITHUB_EVENT_NAME": "workflow_dispatch"}).returncode == 0


def test_job_gate_refuses_when_github_sets_nothing(tmp_path):
    assert gate(tmp_path).returncode == 1


def test_job_gate_follows_the_branch_option(tmp_path):
    render(tmp_path, "--branch", "trunk")
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": "refs/heads/trunk"}).returncode == 0
    assert gate(tmp_path, **PUSH).returncode == 1
    # The ci/ prefix is fixed: it does not follow the branch option.
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": "refs/heads/ci/x"}).returncode == 0
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": "refs/heads/trunk/x"}).returncode == 1


def test_the_self_hosted_workflow_starts_on_ci_branches_and_reports_failure():
    doc = yaml.safe_load((REPO / ".github" / "workflows" / "ci-self-hosted.yml").read_text())
    assert _triggers(doc)["push"]["branches"] == ["main", "ci/**"]
    # A failed suite must show as a failed run: nothing may turn it into a pass.
    for name, job in doc["jobs"].items():
        assert "continue-on-error" not in job, name
        for step in job.get("steps", []):
            assert "continue-on-error" not in step, (name, step.get("name"))
            script = step.get("run", "")
            if "ci-run-tests.sh" in script or ("pytest" in script and "tee" in script):
                # The suite's exit status must not be discarded.
                assert "|| true" not in script and "|| :" not in script, script
                assert "-m pytest" not in script or "set -o pipefail" in script, script
    # Every job runs its tests through the one script, whose exit status is pytest's own
    # (tests/test_ci_run_tests.py runs it with a failing pytest).
    for name, job in doc["jobs"].items():
        assert any("ci-run-tests.sh" in s.get("run", "") for s in job["steps"]), name
    for bad in ("|| true", "|| :"):
        assert bad not in RUN_TESTS.read_text()


def _expr(value) -> str:
    return " ".join(str(value).split())


def _main_or(main: str, other: str) -> str:
    return "${{ github.ref == 'refs/heads/main' && " + main + " || " + other + " }}"


def _tests_step(job: dict) -> dict:
    (step,) = [s for s in job["steps"] if "ci-run-tests.sh" in s.get("run", "")]
    return step


def test_a_full_suite_runs_in_its_own_job_and_only_when_the_test_job_asks():
    """The full job is created after the test job, so it queues behind the small runs already waiting.
    A failed test job skips it (no status function in the condition): that commit is known bad already."""
    jobs = yaml.safe_load(SELF_HOSTED_WORKFLOW.read_text())["jobs"]
    run = _tests_step(jobs["test"])
    assert run.get("id") == "run"
    assert _expr(jobs["test"]["outputs"]["full"]) == "${{ steps.run.outputs.full }}"
    assert "--defer-full" in run["run"], "the test job must never hold the box for a full suite"
    assert jobs["full"]["needs"] == "test"
    assert _expr(jobs["full"]["if"]) == "needs.test.outputs.full == 'yes'"
    full = _tests_step(jobs["full"])["run"]
    assert "--mode full" in full and "--defer-full" not in full


def test_waiting_pushes_to_main_collapse_to_the_newest_and_a_started_run_finishes():
    """GitHub keeps one running and one waiting run per group; a newer one replaces the one waiting."""
    doc = yaml.safe_load(SELF_HOSTED_WORKFLOW.read_text())
    # A newer push to a branch replaces both jobs of its older run. On main the group is the run's
    # own id, so it never groups two pushes.
    assert _expr(doc["concurrency"]["group"]) == (
        "ci-self-hosted-" + _main_or("github.run_id", "github.ref_name"))
    assert doc["concurrency"]["cancel-in-progress"] is True
    for name in ("test", "full"):
        assert {k: _expr(v) for k, v in doc["jobs"][name]["concurrency"].items()} == {
            "group": f"ci-self-hosted-{name}-" + _main_or("'main'", "github.run_id"),
            "cancel-in-progress": "False"}, name


def test_main_is_tested_at_its_tip_against_the_last_tested_commit():
    """Known-bad: with the push before as the base, a push whose run was replaced is tested by no run."""
    doc = yaml.safe_load(SELF_HOSTED_WORKFLOW.read_text())
    assert "github.event.before" not in SELF_HOSTED_WORKFLOW.read_text()
    for name in ("test", "full"):
        job = doc["jobs"][name]
        (checkout,) = [s for s in job["steps"] if "actions/checkout" in s.get("uses", "")]
        assert _expr(checkout["with"]["ref"]) == _main_or("'refs/heads/main'", "github.sha"), name
        run = _tests_step(job)["run"]
        # Beside the checkout: `git clean` empties the checkout itself before every job.
        assert '--main-record "${GITHUB_WORKSPACE%/*}/main-tested"' in run, name
        assert '"$GITHUB_REF" = refs/heads/main' in run, "only main may use the record"
        # Event data reaches the script through the environment, never pasted into the shell text.
        assert "${{" not in run, name
    run = _tests_step(doc["jobs"]["test"])["run"]
    assert "--base origin/main" in run
    assert "ci/*.full) mode=full" in run and "workflow_dispatch" in run


# A failed job-started hook only fails one step: the runner still runs later steps marked
# `if: always()` (Runner.Worker/JobExtension.cs adds the hook as an ordinary pre-job step). So a
# refusal has to kill the process running the job. `job` below stands in for that process: a
# shell under the given name that runs the gate the way the runner does (`<shell> -e <gate>`)
# and then one more step, which writes a marker file.
PULL = {**PUSH, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"}
ME = pwd.getpwuid(os.getuid()).pw_name


def job(tmp_path: Path, name: str, env: dict, *render_args: str) -> tuple[int, bool]:
    """(exit code of the stand-in job process, whether its later step ran)."""
    render(tmp_path, *render_args)
    shell = next(p for p in ("/bin/dash", "/bin/bash") if os.path.exists(p))
    worker = tmp_path / name
    worker.symlink_to(shell)  # a link, not a copy: macOS kills a copied system binary
    marker = tmp_path / "later-step-ran"
    steps = tmp_path / "steps.sh"
    gate_path = tmp_path / "units" / "job-gate-example-some.repo.sh"
    steps.write_text(f'sh -e "{gate_path}" || true\n: > "{marker}"\n')
    res = subprocess.run([str(worker), str(steps)], capture_output=True, text=True, timeout=30,
                         env={"PATH": os.environ["PATH"], **env})
    return res.returncode, marker.exists()


def test_a_refused_job_is_killed_before_its_later_steps(tmp_path):
    code, later_step_ran = job(tmp_path, "Runner.Worker", PULL)
    assert code == -signal.SIGKILL
    assert not later_step_ran


def test_an_allowed_job_is_left_alone(tmp_path):
    assert job(tmp_path, "Runner.Worker", PUSH) == (0, True)


def test_a_refused_job_is_killed_when_the_worker_has_another_name(tmp_path):
    # The runner updates itself; if its worker is ever renamed, the gate still kills its parent.
    code, later_step_ran = job(tmp_path, "Renamed.Worker", PULL, "--gate-user", ME)
    assert code == -signal.SIGKILL
    assert not later_step_ran


def test_known_bad_a_refusal_that_only_exits_lets_the_later_step_run(tmp_path):
    # Not the runner's worker and not the runner's user: the gate only refuses, as the first
    # version did for every job. The later step runs, which is why the kill is needed, and
    # why the two tests above would fail without it.
    code, later_step_ran = job(tmp_path, "Renamed.Worker", PULL, "--gate-user", "no-such-user")
    assert (code, later_step_ran) == (0, True)


def test_gate_user_cannot_be_changed_for_an_install():
    res = run("install", "--repo", "example/some.repo", "--gate-user", "someone")
    assert res.returncode == 2
    assert "render only" in res.stderr


def test_render_allows_only_a_private_resolver(tmp_path):
    (tmp_path / "resolv.conf").write_text(
        "# router\nnameserver 192.168.1.1\nnameserver 9.9.9.9\nnameserver 127.0.0.53\n")
    _, svc = render(tmp_path)
    assert svc["IPAddressAllow"] == ["192.168.1.1"]


@pytest.mark.parametrize("args", [
    ("render", "--repo", "no-slash", "--out", "x"),
    ("render", "--repo", "a/b;rm -rf", "--out", "x"),
    ("render", "--repo", "a/b", "--out", "x", "--cpus", "1.5"),
    ("render", "--repo", "a/b", "--out", "x", "--cpus", "0"),
    ("render", "--repo", "a/b", "--out", "x", "--memory", "lots"),
    ("render", "--repo", "a/b", "--out", "x", "--branch", "x';id;'"),
    ("render", "--out", "x"),
    ("frobnicate",),
])
def test_bad_arguments_exit_2_and_write_nothing(args, tmp_path):
    args = tuple(str(tmp_path / "x") if a == "x" else a for a in args)
    res = run(*args)
    assert res.returncode == 2, res.stderr
    assert not (tmp_path / "x").exists()


def test_host_guard_refuses_a_host_that_is_not_listed():
    assert run("check-host", "moses").returncode == 0
    assert run("check-host", "esther").returncode == 0
    refused = run("check-host", "some-prod-box")
    assert refused.returncode == 3
    assert "some-prod-box" in refused.stderr
    assert run("check-host", "some-prod-box", "--allow-host", "some-prod-box").returncode == 0
    assert run("check-host", "some-prod-box", "--allow-host", "another").returncode == 3


def test_install_and_uninstall_refuse_without_root_on_linux():
    # On macOS the Linux check answers first; on Linux CI (not root) the root check does.
    for mode in ("install", "uninstall"):
        res = run(mode, "--repo", "a/b", "--allow-host", "any")
        assert res.returncode == 1, (mode, res.stderr)
        assert re.search(r"Linux|root", res.stderr)


def test_tarball_checksum_accepts_the_match_and_refuses_the_rest(tmp_path):
    blob = tmp_path / "runner.tar.gz"
    blob.write_bytes(b"not really a tarball")
    good = hashlib.sha256(blob.read_bytes()).hexdigest()
    assert run("verify-tarball", "--file", str(blob), "--sha256", good).returncode == 0
    bad = run("verify-tarball", "--file", str(blob), "--sha256", "0" * 64)
    assert bad.returncode == 4
    assert "checksum" in bad.stderr.lower()


def test_pinned_runner_release_is_a_version_and_two_full_hashes():
    text = INSTALLER.read_text()
    assert re.search(r'^RUNNER_VERSION="\d+\.\d+\.\d+"$', text, re.M)
    hashes = re.findall(r'^RUNNER_SHA256_(X64|ARM64)="([0-9a-f]{64})"$', text, re.M)
    assert sorted(arch for arch, _ in hashes) == ["ARM64", "X64"]
    assert len({digest for _, digest in hashes}) == 2


def test_installer_is_in_the_deploy_map():
    assert re.search(r'^register "ops/scripts/install/install-ci-runner\.sh"\s', UPDATE_SH.read_text(), re.M)


# ── The suite must survive collection on a host that is not a fleet agent ──────────
# First real run on the CI box (2026-12-23): pytest died while collecting, rc 3, zero
# tests run. Two causes, each with its own check below: a test file that calls
# sys.exit when imported, and code that exits when no agent identity is set.

import ast
import sys
import warnings

TEST_DIRS = (REPO / "tests", REPO / "core" / "governance" / "tests")


def _is_main_guard(node: ast.stmt) -> bool:
    return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__")


def _is_exit(node: ast.AST) -> bool:
    if isinstance(node, ast.Raise) and node.exc is not None:
        target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        return isinstance(target, ast.Name) and target.id == "SystemExit"
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Attribute):
        return (f.attr in ("exit", "_exit") and isinstance(f.value, ast.Name)
                and f.value.id in ("sys", "os"))
    return isinstance(f, ast.Name) and f.id in ("exit", "quit")


def import_time_exits(source: str) -> list[int]:
    """Lines where a module exits when it is imported: outside any function or class,
    and outside `if __name__ == "__main__":`."""
    lines: list[int] = []

    def walk(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if _is_main_guard(node):
                walk(node.orelse)
                continue
            blocks = [getattr(node, name, []) for name in ("body", "orelse", "finalbody")]
            blocks += [h.body for h in getattr(node, "handlers", [])]
            blocks += [c.body for c in getattr(node, "cases", [])]
            if any(blocks):
                for block in blocks:
                    walk(block)
                # the header of the block (`if sys.exit(): ...`) is not searched: no real case
                continue
            lines.extend(n.lineno for n in ast.walk(node)
                         if _is_exit(n) and not _inside_lambda(node, n))

    with warnings.catch_warnings():  # another file's string escapes are not this check's business
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    walk(tree.body)
    return sorted(set(lines))


def _inside_lambda(root: ast.AST, target: ast.AST) -> bool:
    return any(target is not lam and target in ast.walk(lam)
               for lam in ast.walk(root) if isinstance(lam, ast.Lambda))


@pytest.mark.parametrize("source", [
    "import sys\nsys.exit(0)\n",
    "import sys\nFAILS = []\nsys.exit(1 if FAILS else 0)\n",
    "import sys\nif not callable(len):\n    sys.exit(1)\n",
    "try:\n    import nothing\nexcept ImportError:\n    raise SystemExit(1)\n",
    "import os\nfor _ in range(1):\n    os._exit(0)\n",
    "if __name__ == '__main__':\n    pass\nelse:\n    exit(1)\n",
])
def test_known_bad_an_exit_at_import_is_found(source):
    assert import_time_exits(source)


@pytest.mark.parametrize("source", [
    "import sys\nif __name__ == '__main__':\n    sys.exit(0)\n",
    "import sys\ndef main():\n    sys.exit(1)\n",
    "import sys\nclass T:\n    def test_x(self):\n        raise SystemExit(2)\n",
    "import sys\nBODY = 'sys.exit(1)'\nstop = lambda: sys.exit(1)\n",
])
def test_an_exit_that_does_not_run_at_import_is_not_flagged(source):
    assert import_time_exits(source) == []


def test_no_test_file_exits_when_imported():
    found = {}
    for directory in TEST_DIRS:
        for path in sorted(directory.rglob("*.py")):
            if path.name.startswith("test_") or path.name == "conftest.py":
                lines = import_time_exits(path.read_text())
                if lines:
                    found[str(path.relative_to(REPO))] = lines
    assert not found, (
        "these files exit while pytest imports them, which aborts the whole session; "
        "put the exit under `if __name__ == \"__main__\":` and report through a test: "
        f"{found}")


def _collect(target: Path, home: Path, **env: str) -> subprocess.CompletedProcess:
    """Collect `target` as a host with nothing of the fleet's would: empty HOME, bare env."""
    clean = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8", **env}
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(target), "--collect-only", "-q",
         "-p", "no:cacheprovider", "--continue-on-collection-errors"],
        cwd=REPO, env=clean, capture_output=True, text=True, timeout=300)


def _workflow_job_env() -> dict[str, str]:
    doc = yaml.safe_load(SELF_HOSTED_WORKFLOW.read_text())
    for name, job in doc["jobs"].items():
        assert "env" not in job, f"{name}: one environment for every job, set at the top of the workflow"
    return {k: str(v) for k, v in doc.get("env", {}).items()}


def test_known_bad_collection_check_sees_an_aborted_session(tmp_path):
    bad = tmp_path / "suite"
    bad.mkdir()
    (bad / "test_exits.py").write_text("import sys\nsys.exit(0)\n")
    done = _collect(bad, tmp_path)
    assert done.returncode == 3 and "INTERNALERROR" in done.stdout + done.stderr


def test_the_suite_collects_on_a_host_that_is_not_a_fleet_agent(tmp_path):
    """With only what the workflow sets, collection must not abort. Single files that
    cannot be imported there are reported as errors (rc 2) and the rest still runs."""
    home = tmp_path / "home"
    home.mkdir()
    done = _collect(REPO / "tests", home, **_workflow_job_env())
    out = done.stdout + done.stderr
    assert "INTERNALERROR" not in out, out[-3000:]
    # 1 or 2: some files could not be imported and are listed; 3 is the aborted session.
    assert done.returncode in (0, 1, 2), out[-3000:]
    assert re.search(r"\b[1-9][0-9]{2,} tests collected", out), out[-3000:]


def test_the_workflow_keeps_running_past_a_file_that_cannot_be_imported():
    runs = [line for line in RUN_TESTS.read_text().splitlines() if "-m pytest" in line]
    assert runs and all("--continue-on-collection-errors" in r for r in runs)
    assert _workflow_job_env().get("AGENT_NAME"), "no agent identity: task-db exits at import without one"


# ── The job's environment must not change what the tests see (2026-12-23) ────────────────
# The first full run on the CI box had 88 failures that the dev box did not. Three came from
# the job itself, and each is pinned here so the workflow cannot drift back.

_GIT_IDENTITY = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")


def exported_git_identity(env) -> list:
    """The identity variables in `env` that would override a test repo's own author."""
    return sorted(k for k in _GIT_IDENTITY if k in env)


def test_known_bad_an_exported_git_identity_is_found():
    assert exported_git_identity({"GIT_AUTHOR_NAME": "ci", "PATH": "/usr/bin"}) == ["GIT_AUTHOR_NAME"]
    assert exported_git_identity({"AGENT_NAME": "ci"}) == []


def test_the_workflow_exports_no_git_identity():
    """An exported identity beats `git -c user.name=…` and repo config, so tests that tell two
    authors apart saw one (11 failures)."""
    assert exported_git_identity(_workflow_job_env()) == []


def test_the_test_session_itself_carries_no_exported_git_identity():
    """tests/conftest.py removes them, so a developer shell that exports one sees the same suite."""
    import os
    assert exported_git_identity(os.environ) == []


def test_the_workflow_gives_bus_code_an_address_nothing_listens_on():
    from urllib.parse import urlparse
    url = urlparse(_workflow_job_env().get("FLEET_BUS_URL", ""))
    assert url.hostname in ("127.0.0.1", "localhost", "::1"), (
        "FLEET_BUS_URL in the job must be a loopback address: no test may reach a real bus")


def test_the_job_puts_its_own_venv_first_on_path():
    """Scripts under test start `python3` from PATH; with the system one they cannot import
    yaml or pytest and report COULD NOT VERIFY."""
    assert '.venv/bin" >> "$GITHUB_PATH"' in (WORKFLOWS / "ci-self-hosted.yml").read_text()
