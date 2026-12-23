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
    if "push" in triggers and (triggers["push"] or {}).get("branches") != ["main"]:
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
    assert [name for name, job in doc["jobs"].items() if _self_hosted(job)] == ["test-full"]
    assert "fleet-ci" in doc["jobs"]["test-full"]["runs-on"]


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
    {"GITHUB_REPOSITORY": "someone/fork"},
    {"GITHUB_REPOSITORY": ""},
])
def test_job_gate_refuses_everything_else(change, tmp_path):
    res = gate(tmp_path, **{**PUSH, **change})
    assert res.returncode == 1
    assert "refused" in res.stderr


def test_job_gate_refuses_when_github_sets_nothing(tmp_path):
    assert gate(tmp_path).returncode == 1


def test_job_gate_follows_the_branch_option(tmp_path):
    render(tmp_path, "--branch", "trunk")
    assert gate(tmp_path, **{**PUSH, "GITHUB_REF": "refs/heads/trunk"}).returncode == 0
    assert gate(tmp_path, **PUSH).returncode == 1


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
