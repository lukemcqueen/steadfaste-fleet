"""Doctor checks for the test system: red main, capped full runs, receipt gate wiring, private slot pools.

Each check gets a known-bad case that must not pass. Everything runs in a throwaway home.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "ops" / "scripts" / "manage" / "fleet_doctor" / "test_lanes.py"
JOB = REPO / "ops" / "scripts" / "agent" / "agent-post-landing-suite.py"
LIB = REPO / "ops" / "scripts" / "lib"


class Res:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail="", fix=""):
        self.checks.append((name, status, detail, fix))


def git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
               GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    deploy = home / ".steadfaste-fleet"
    (deploy / "scripts" / "lib").mkdir(parents=True)
    (deploy / "venv" / "bin").mkdir(parents=True)
    (deploy / "venv" / "bin" / "python3").symlink_to(sys.executable)
    fleet = home / "steadfaste-fleet"
    fleet.mkdir()
    git(fleet, "init", "-q", "-b", "main")
    (fleet / "a.txt").write_text("a\n")
    git(fleet, "add", "a.txt")
    git(fleet, "commit", "-q", "-m", "one")
    git(fleet, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setenv("HOME", str(home))
    for key in ("FLEET_DEPLOY_HOME", "STEADFASTE_STATE_DIR", "STEADFASTE_HEAVY_SLOT_DIR", "FLEET_POST_LANDING_REPO",
                "FLEET_POST_LANDING_SUITE", "FLEET_POST_LANDING_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("doctor_test_lanes", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Host:
        pass

    h = Host()
    h.home, h.deploy, h.fleet, h.mod, h.state = home, deploy, fleet, mod, deploy / "state"
    h.tip = git(fleet, "rev-parse", "HEAD")

    def one(check):
        res = Res()
        check(res)
        (row,) = res.checks
        return row
    h.one = one

    def result(**fields):
        d = h.state / "post-landing"
        d.mkdir(parents=True, exist_ok=True)
        data = {"tip": h.tip, "status": "green", "finished": time.time(), "summary": "9 passed", "failing": []}
        data.update(fields)
        (d / "result.json").write_text(json.dumps(data))
    h.result = result

    def land(n=1):
        for i in range(n):
            git(fleet, "commit", "-q", "--allow-empty", "-m", f"more {i}")
        git(fleet, "update-ref", "refs/remotes/origin/main", "HEAD")
    h.land = land
    return h


def deploy_job(h):
    shutil.copy(JOB, h.deploy / "scripts" / "agent-post-landing-suite.py")


def test_main_suite_fails_when_main_is_red_and_passes_when_green(host):
    check = host.mod.check_post_landing_suite
    assert host.one(check)[1] == "FAIL", "the job is not deployed"
    deploy_job(host)
    assert host.one(check)[1] == "INFO", "just deployed, no result yet"
    old = time.time() - 4 * 3600
    os.utime(host.deploy / "scripts" / "agent-post-landing-suite.py", (old, old))
    assert host.one(check)[1] == "WARN", "deployed for hours and never ran"
    host.result()
    name, status, detail, _ = host.one(check)
    assert status == "PASS" and "green at " + host.tip[:9] in detail
    host.result(status="red", failing=["tests/test_x.py::test_y"])
    name, status, detail, fix = host.one(check)
    assert status == "FAIL" and "tests/test_x.py::test_y" in detail
    host.result(status="error", error="stopped after the run timeout")
    assert host.one(check)[1] == "WARN", "no verdict is not green"


def test_main_suite_warns_when_the_result_is_far_behind_main(host):
    deploy_job(host)
    check = host.mod.check_post_landing_suite
    host.result()
    host.land(3)
    assert host.one(check)[1] == "PASS", "a few commits behind while a run catches up is normal"
    host.result(finished=time.time() - 25 * 3600)
    assert host.one(check)[1] == "WARN", "a day old and behind"
    host.result()
    host.land(20)
    assert host.one(check)[1] == "WARN", "more than 20 commits behind"
    host.result(tip="0" * 40)
    assert host.one(check)[1] == "WARN", "a tip that is not in the repo cannot be called current"


def test_main_suite_is_reported_off_not_green_where_it_is_switched_off(host):
    deploy_job(host)
    host.result()
    (host.deploy / "agent.env").write_text("FLEET_POST_LANDING_SUITE=off\n")
    name, status, detail, _ = host.one(host.mod.check_post_landing_suite)
    assert status == "INFO" and "switched off" in detail


def test_two_capped_full_runs_in_a_day_fail(host):
    check = host.mod.check_capped_full_runs
    assert host.one(check)[1] == "PASS"
    ledger = host.state / "heavy-slots" / "ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    now = time.time()

    def rows(*entries):
        ledger.write_text("".join(json.dumps(e) + "\n" for e in entries))
    capped = {"lane": "long", "outcome": "capped", "label": "pytest:x", "ts": now - 60}
    rows({"lane": "long", "outcome": "ran", "ts": now}, {"lane": "quick", "outcome": "capped", "ts": now},
         dict(capped, ts=now - 2 * 86400))
    assert host.one(check)[1] == "PASS", "a quick-lane cap and an old cap are not capped full runs"
    rows(capped)
    assert host.one(check)[1] == "WARN"
    rows(capped, capped)
    name, status, detail, fix = host.one(check)
    assert status == "FAIL" and "Do not raise the cap" in fix


def test_receipt_gates_fail_until_validator_selector_and_both_gates_are_deployed(host):
    check = host.mod.check_test_receipt_gates
    lib = host.deploy / "scripts" / "lib"
    assert host.one(check)[1] == "FAIL"
    shutil.copy(LIB / "test-select.py", lib)
    (lib / "test-receipt-check.py").write_text("import sys\nsys.exit(0)\n")
    name, status, detail, _ = host.one(check)
    assert status == "FAIL" and "does not run" in detail, "a validator that is not the validator"
    for f in ("test-receipt-check.py", "always-review-paths.txt"):
        if (LIB / f).exists():
            shutil.copy(LIB / f, lib)
    assert "pre-push" in host.one(check)[2]
    shutil.copy(REPO / "ops" / "scripts" / "pre-push-pull", host.deploy / "scripts" / "pre-push-pull")
    assert "close gate" in host.one(check)[2]
    tool = host.deploy / "tools" / "loop-governance"
    tool.mkdir(parents=True)
    (tool / "loop-gov-mcp.py").write_text("# an old server that never heard of receipts\n")
    assert host.one(check)[1] == "FAIL"
    shutil.copy(REPO / "mcp-servers" / "loop-gov-mcp.py", tool)
    log = host.state / "test-receipts" / "gate-log.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"ts": int(time.time()), "gate": "push", "outcome": "would-refuse"}) + "\n"
                   + json.dumps({"ts": int(time.time()) - 30 * 86400, "gate": "close", "outcome": "covered"}) + "\n")
    name, status, detail, _ = host.one(check)
    assert status == "PASS" and "push would-refuse 1" in detail and "close covered" not in detail
    modes = json.loads(subprocess.run(
        [sys.executable, "-c", "import importlib.util,json,sys;s=importlib.util.spec_from_file_location('v',sys.argv[1]);"
                               "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(json.dumps(m.ENFORCE))",
         str(LIB / "test-receipt-check.py")], capture_output=True, text=True, check=True).stdout)
    for gate, on in modes.items():
        assert f"{gate}: {'enforce' if on else 'observe'}" in detail, "the doctor must show the mode the code is in"
    observing = [g for g, on in modes.items() if not on]
    if observing:
        log.write_text("".join(json.dumps({"ts": int(time.time()), "gate": observing[0], "mode": "observe",
                                           "outcome": "covered"}) + "\n" for _ in range(20)))
        name, status, detail, fix = host.one(check)
        assert status == "WARN" and "20 decisions in observe mode" in detail and "gate-log.jsonl" in fix


def test_a_repo_with_its_own_load_guard_is_reported_and_a_caller_of_the_scheduler_is_not(host):
    check = host.mod.check_private_slot_pools

    def repo(name, files):
        d = host.home / "Developer" / "X" / name
        d.mkdir(parents=True)
        git(d, "init", "-q", "-b", "main")
        for rel, text in files.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text)
        git(d, "add", "-A")
        git(d, "commit", "-q", "-m", "x")
        return d

    guard = ("import os\n\ndef wait_for_slot():\n    if os.getloadavg()[0] > 8:\n"
             "        raise SystemExit('host too busy: refusing to start the tests')\n")
    repo("clean", {"run.py": "print('tests')\n"})
    repo("caller", {"bin/test": "#!/bin/bash\n# flock-free: the slot comes from heavy-slot.py; it never refuses\n"
                                "exec python3 ~/.steadfaste-fleet/scripts/lib/heavy-slot.py run --lane long -- rspec\n"})
    repo("only-tests", {"tests/test_guard.py": guard})
    assert host.one(check)[1] == "PASS"
    repo("private", {"src/load_guard.py": guard})
    name, status, detail, fix = host.one(check)
    assert status == "WARN" and "private (src/load_guard.py)" in detail and "caller" not in detail
    assert "only-tests" not in detail and "heavy-slot.py run" in fix
    (host.fleet / "guard.py").write_text(guard)
    git(host.fleet, "add", "-A")
    git(host.fleet, "commit", "-q", "-m", "g")
    assert "steadfaste-fleet (" not in host.one(check)[2], "the scheduler's own repo is not a private pool"


def test_the_checks_run_in_the_doctor_and_the_module_is_deployed():
    cli = (REPO / "ops" / "scripts" / "manage" / "fleet_doctor" / "cli.py").read_text()
    assert "from .test_lanes import check_test_lanes" in cli and cli.count("check_test_lanes,") >= 1
    update = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert '"ops/scripts/manage/fleet_doctor/test_lanes.py"' in update


def test_one_crashing_check_does_not_hide_the_others(host, monkeypatch):
    monkeypatch.setattr(host.mod, "check_capped_full_runs", lambda res: 1 / 0)
    res = Res()
    host.mod.check_test_lanes(res)
    statuses = {name: status for name, status, _, _ in res.checks}
    assert len(res.checks) == 4 and "WARN" in statuses.values()


# Friction fix (cycle 17890, review ADV-0-1): another repo's capped suite must not block this repo's push, but an
# unknown or blank repo still counts (fail closed), and this repo's own caps still FAIL.
def _capped_rows(host, *repos):
    ledger = host.state / "heavy-slots" / "ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for repo in repos:
        row = {"lane": "long", "outcome": "capped", "label": "x", "ts": time.time() - 60}
        if repo is not None:
            row["repo"] = repo
        rows.append(row)
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_other_repos_capped_runs_warn_instead_of_failing_the_push(host):
    _capped_rows(host, *["kjvm"] * 7)
    name, status, detail, _ = host.one(host.mod.check_capped_full_runs)
    assert status == "WARN" and "kjvm" in detail


@pytest.mark.parametrize("repos", [(None, None), ("", ""), ("steadfaste-fleet", "steadfaste-fleet"),
                                   ("kjvm", "steadfaste-fleet", "steadfaste-fleet"), (None, "kjvm", "")])
def test_own_blank_or_legacy_capped_runs_still_fail(host, repos):
    _capped_rows(host, *repos)
    assert host.one(host.mod.check_capped_full_runs)[1] == "FAIL", f"known-bad: {repos} must still fail the push"


def test_one_own_cap_among_many_foreign_ones_only_warns(host):
    _capped_rows(host, "steadfaste-fleet", *["kjvm"] * 6)
    name, status, detail, _ = host.one(host.mod.check_capped_full_runs)
    assert status == "WARN" and "kjvm" in detail


def test_doctor_and_heavy_slot_agree_on_the_repo_identity(host, tmp_path):
    lib = importlib.util.spec_from_file_location("hs_parity", Path(__file__).resolve().parent.parent / "ops/scripts/lib/heavy-slot.py")
    hs = importlib.util.module_from_spec(lib)
    lib.loader.exec_module(hs)
    wt = tmp_path / "other-name"
    git(host.fleet, "worktree", "add", "-q", str(wt))
    for where in (host.fleet, wt, tmp_path):
        assert host.mod._repo_identity(str(where)) == hs.repo_identity(str(where)), where
    assert host.mod._repo_identity(str(wt)) == "steadfaste-fleet"
