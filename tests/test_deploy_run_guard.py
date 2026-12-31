"""A deploy must not break the script that started it, and a slow deploy must be seen.

2026-12-24: a fleet-dogfood.sh run took 1,313 s and ended in a shell syntax error. The deploy had
written a new fleet-dogfood.sh into the very file bash was still reading (cp writes in place, so
the running shell carried on at its old byte offset in new text), and nothing said the run was slow.

Guards tested here:
  1. fleet-update.sh copy_file puts a new file in place by rename, never by writing into the old one.
  2. fleet-dogfood.sh is one brace group, so bash reads all of it before it runs any of it.
  3. fleet-dogfood.sh records every run (start, phases, end) and says so when a run passes its limit.
  4. fleet-doctor's "Deploy run time" check warns on a slow run and on a run that never finished.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
UPDATE = SCRIPTS / "fleet-update.sh"
DOGFOOD = SCRIPTS / "fleet-dogfood.sh"

RUNNING_V1 = "sleep 2\necho done-v1\n"
# Longer than v1's first line, so v1's read offset lands inside a word of v2.
NEW_V2 = "echo " + "A" * 40 + "\necho replaced\n"


def bash_function(script: Path, name: str) -> str:
    text = script.read_text()
    start = text.index(f"\n{name}() {{") + 1
    return text[start:text.index("\n}\n", start) + 3]


def start_running_script(path: Path) -> subprocess.Popen:
    path.write_text(RUNNING_V1)
    proc = subprocess.Popen(["bash", str(path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(0.7)                       # bash has read line 1 and is inside `sleep 2`
    return proc


def test_known_bad_writing_into_a_running_script_breaks_it(tmp_path):
    """The defect itself: without it reproduced here, the guard below proves nothing."""
    script, new = tmp_path / "run.sh", tmp_path / "new.sh"
    new.write_text(NEW_V2)
    proc = start_running_script(script)
    subprocess.run(["cp", str(new), str(script)], check=True)        # what copy_file did before
    out, _ = proc.communicate(timeout=30)
    assert out != "done-v1\n", "an in-place overwrite no longer breaks a running script: revisit this test"


def copy_functions() -> str:
    return "\n".join(bash_function(UPDATE, name) for name in
                     ("_install_over", "_deploy_executable", "copy_file"))


def run_copy_file(tmp_path: Path, src: Path, dest: Path) -> subprocess.CompletedProcess:
    """Run the real copy_file (and the helper it uses) cut from the committed script."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    harness = "\n".join([
        "set -euo pipefail",
        f"REPO_DIR={str(src.parent)!r}; STATE_DIR={str(state)!r}; FLEET_DEPLOY_HOME={str(tmp_path / 'deploy')!r}",
        "DRY_RUN=false; COPIED=0",
        'warn() { echo "WARN: $*" >&2; }',
        '_fleet_label() { echo "com.fleet.$1"; }',
        copy_functions(),
        'copy_file "$1" "$2"',
    ])
    return subprocess.run(["bash", "-c", harness, "copy_file", str(src), str(dest)],
                          capture_output=True, text=True, timeout=60)


def test_copy_file_does_not_break_a_script_that_is_running(tmp_path):
    src = tmp_path / "src" / "run.sh"
    src.parent.mkdir()
    src.write_text(NEW_V2)
    src.chmod(0o755)
    dest = tmp_path / "deployed" / "run.sh"
    dest.parent.mkdir()
    proc = start_running_script(dest)
    before = dest.stat().st_ino

    done = run_copy_file(tmp_path, src, dest)
    assert done.returncode == 0, done.stderr
    out, _ = proc.communicate(timeout=30)

    assert out == "done-v1\n", f"the running script was disturbed by the deploy: {out!r}"
    assert dest.stat().st_ino != before, "the deployed file was written in place"
    assert dest.read_text().endswith(NEW_V2) and "# SOURCE:" in dest.read_text()
    assert os.access(dest, os.X_OK)
    assert [p.name for p in dest.parent.iterdir()] == ["run.sh"], "a staging file was left behind"
    manifest = (tmp_path / "state" / "deploy-manifest.txt").read_text()
    assert manifest.startswith(f"{dest}=") and manifest.count("\n") == 1


def test_copy_file_keeps_a_symlinked_destination_a_symlink(tmp_path):
    """A rename would replace the link with a file; a linked destination is still written through."""
    src = tmp_path / "src" / "note.md"
    src.parent.mkdir()
    src.write_text("new\n")
    real = tmp_path / "real.md"
    real.write_text("old\n")
    dest = tmp_path / "deployed" / "note.md"
    dest.parent.mkdir()
    dest.symlink_to(real)

    done = run_copy_file(tmp_path, src, dest)
    assert done.returncode == 0, done.stderr
    assert dest.is_symlink() and real.read_text() == "new\n"


# ── fleet-dogfood.sh ────────────────────────────────────────────────────────────

def dogfood_home(tmp_path: Path, doctor: str) -> tuple[Path, dict]:
    """A home whose account may run dogfood, with a stand-in doctor."""
    home = tmp_path / "home"
    repo = home / "steadfaste-fleet"
    (repo / "docs").mkdir(parents=True)
    (repo / "ops" / "scripts" / "manage").mkdir(parents=True)
    (repo / "ops" / "scripts" / "manage" / "fleet-doctor.py").write_text(doctor)
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    account = home
    if shutil.which("getent"):
        out = subprocess.run(["getent", "passwd", str(os.getuid())], capture_output=True, text=True).stdout
        account = out.split(":")[5] if out.count(":") >= 5 else home
    (repo / "docs" / "fleet-committers.txt").write_text(f"{account} full\n")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "seed"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    return home, env


def test_dogfood_is_read_whole_before_any_of_it_runs(tmp_path):
    """Known-bad: a copy cut short. Read line by line it would run its first half; read whole it runs nothing."""
    home, env = dogfood_home(tmp_path, "print('ok')\n")
    lines = DOGFOOD.read_text().splitlines(keepends=True)
    cut = tmp_path / "fleet-dogfood-cut.sh"
    cut.write_text("".join(lines[:-1]))
    done = subprocess.run(["bash", str(cut), "--not-an-option"], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode != 0
    assert "unknown arg" not in done.stdout and "heavy-slot.py not found" not in done.stderr, \
        "part of a truncated fleet-dogfood.sh ran: the script is not read whole before it starts"
    whole = subprocess.run(["bash", str(DOGFOOD), "--not-an-option"], capture_output=True, text=True, env=env,
                           timeout=60)
    assert whole.returncode == 2 and "unknown arg" in whole.stdout, whole.stdout + whole.stderr


def read_runs(home: Path) -> list[dict]:
    log = home / ".steadfaste-fleet" / "state" / "dogfood-runs.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.mark.parametrize("case", ["clean", "dirty", "main-moves", "unsupported-tip", "updater-fails"])
def test_dogfood_deploys_only_the_pinned_commit_when_the_remote_has_advanced(tmp_path, case):
    home, env = dogfood_home(tmp_path, "print('all good')\n")
    repo = home / "steadfaste-fleet"
    updater = repo / "ops/scripts/fleet-update.sh"
    observed = tmp_path / "deployed-sha"
    installed = tmp_path / "deployed-payload"
    payload = repo / "payload.txt"
    real_git = shutil.which("git")

    def git(*args):
        return subprocess.check_output(
            [real_git, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            env=env, cwd=repo, text=True, stderr=subprocess.PIPE).strip()

    initial = git("rev-parse", "HEAD")
    contract = "# fleet-pinned-deploy-v1\n" if case != "unsupported-tip" else ""
    updater_exit = 7 if case == "updater-fails" else 0
    observe = f'''
printf '%s\\n' "$0" "$@" "$FLEET_REPO" > "{observed}"
git -C "$(dirname "$0")" rev-parse HEAD >> "{observed}"
'''
    if case == "main-moves":
        # Use the real option parsing and source validation, then copy one
        # file with the real updater helper. Omit host service operations.
        shutil.copytree(SCRIPTS / "install", updater.parent / "install")
        (repo / "AGENTS.md").write_text("Test checkout\n")
        env["FLEET_DEPLOY_HOME"] = str(tmp_path / "deploy")
        updater_prefix = UPDATE.read_text().split("# ── Deploy-in-progress marker", 1)[0]
        updater.write_text(updater_prefix + copy_functions() + observe + f'''
STATE_DIR="$FLEET_DEPLOY_HOME/state"
COPIED=0
copy_file "$REPO_DIR/payload.txt" "{installed}"
''')
    else:
        updater.write_text(contract + observe + f"exit {updater_exit}\n")
    payload.write_text("tested payload\n")
    git("add", "-A")
    git("commit", "-qm", "tested revision")
    target = git("rev-parse", "HEAD")
    updater.write_text(f'echo wrong > "{observed}"\nexit 97\n')
    payload.write_text("newer untested payload\n")
    git("commit", "-qam", "later, untested revision")
    later = git("rev-parse", "HEAD")
    git("branch", "-M", "main")
    git("clone", "-q", "--bare", ".", str(tmp_path / "origin.git"))
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    git("fetch", "-q", "origin", "main")
    git("reset", "--hard", initial)
    if case == "dirty":
        (repo / "uncommitted").write_text("do not deploy this tree\n")
    if case == "main-moves":
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        calls = tmp_path / "status-calls"
        shim.write_text(f'''#!/usr/bin/env python3
import subprocess, sys
from pathlib import Path
git = {real_git!r}
args = sys.argv[1:]
done = subprocess.run([git, *args], capture_output=True)
if args == ["-C", {str(repo)!r}, "status", "--porcelain"]:
    calls = Path({str(calls)!r})
    if calls.exists():
        subprocess.run([git, "-C", {str(repo)!r}, "reset", "--hard", {later!r}],
                       check=True, stdout=subprocess.DEVNULL)
    calls.touch()
sys.stdout.buffer.write(done.stdout)
sys.stderr.buffer.write(done.stderr)
sys.exit(done.returncode)
''')
        shim.chmod(0o700)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
    done = subprocess.run(["bash", str(DOGFOOD), f"--deploy-tip={target}"],
                          capture_output=True, text=True, env=env, timeout=60)
    assert git("rev-parse", "origin/main") == later
    if case == "dirty":
        assert done.returncode != 0 and "clean main checkout" in done.stdout + done.stderr
        assert not observed.exists() and git("rev-parse", "HEAD") == initial
    elif case == "unsupported-tip":
        assert done.returncode != 0 and "does not support pinned deployment" in done.stdout
        assert not observed.exists()
    else:
        assert (done.returncode == 0) is (case != "updater-fails"), done.stdout + done.stderr
        assert git("rev-parse", "HEAD") == (later if case == "main-moves" else target)
        source, pin, permanent, deployed_sha = observed.read_text().splitlines()
        assert pin == f"--pinned-tip={target}" and Path(permanent) == repo and deployed_sha == target
        assert not Path(source).exists()
        assert ("all good" in done.stdout) is (case != "updater-fails")
        if case == "main-moves":
            assert payload.read_text() == "newer untested payload\n"
            assert installed.read_text() == "tested payload\n"
    assert git("worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("case", ["valid", "dirty", "wrong-tip", "linked-branch", "same-checkout"])
def test_updater_validates_the_pinned_source_before_writing(tmp_path, case):
    home, env = dogfood_home(tmp_path, "print('all good')\n")
    repo = home / "steadfaste-fleet"
    scripts = repo / "ops/scripts"
    shutil.copy(UPDATE, scripts)
    shutil.copytree(SCRIPTS / "install", scripts / "install")
    (repo / "AGENTS.md").write_text("Test checkout\n")

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                                       cwd=repo, env=env, text=True, stderr=subprocess.PIPE).strip()

    initial = git("rev-parse", "HEAD")
    git("add", "-A")
    git("commit", "-qm", "updater")
    tip = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", tip)
    snapshot = repo if case == "same-checkout" else tmp_path / "snapshot"
    if case == "linked-branch":
        git("worktree", "add", "-qb", "linked", str(snapshot), tip)
    elif case != "same-checkout":
        git("worktree", "add", "-q", "--detach", str(snapshot), tip)
    if case == "dirty":
        (snapshot / "untracked").write_text("local change\n")
    requested = initial if case == "wrong-tip" else tip
    deploy = tmp_path / "deploy"
    done = subprocess.run(["bash", str(snapshot / "ops/scripts/fleet-update.sh"), f"--pinned-tip={requested}"],
                          capture_output=True, text=True, timeout=60,
                          env={**env, "FLEET_REPO": str(repo), "FLEET_DEPLOY_HOME": str(deploy),
                               "FLEET_TEST": "1", "FLEET_TEST_FAIL_AT": "fleet-update-early"})
    assert done.returncode != 0, done.stdout + done.stderr
    if case == "valid":
        assert "FLEET_TEST_FAIL_AT=fleet-update-early" in done.stderr
        assert (deploy / "state/source-dir").read_text().strip() == str(repo.resolve())
    else:
        assert "Pinned deploy requires a clean detached source" in done.stdout
        assert not deploy.exists()


def test_dogfood_records_the_run_and_says_when_it_passes_its_limit(tmp_path):
    home, env = dogfood_home(tmp_path, "import time\ntime.sleep(3)\nprint('all good')\n")
    done = subprocess.run(["bash", str(DOGFOOD), "--doctor-only"], capture_output=True, text=True,
                          env={**env, "FLEET_DOGFOOD_LIMIT_S": "1"}, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "DOGFOOD PASSED" in done.stdout
    # While it ran: a notice naming the phase. At the end: the total against the limit.
    assert "over its 1s limit" in done.stderr and "now in: doctor" in done.stderr, done.stderr
    assert "SLOW" in done.stdout and "limit 1s" in done.stdout, done.stdout

    events = read_runs(home)
    assert [e["ev"] for e in events] == ["start", "phase", "end"]
    assert len({e["run"] for e in events}) == 1 and events[0]["limit"] == 1
    assert events[0]["mode"] == "doctor-only"
    assert events[1]["name"] == "doctor"
    assert events[2]["rc"] == 0 and events[2]["total"] >= 3


def test_dogfood_within_its_limit_is_quiet_and_records_a_failed_run_too(tmp_path):
    home, env = dogfood_home(tmp_path, "print('  ❌ Something: broken')\n")
    done = subprocess.run(["bash", str(DOGFOOD), "--doctor-only"], capture_output=True, text=True, env=env,
                          timeout=120)
    assert done.returncode == 1 and "DOGFOOD FAILED" in done.stdout
    assert "⏱" not in done.stdout + done.stderr
    end = read_runs(home)[-1]
    assert end["ev"] == "end" and end["rc"] == 1


def test_ordinary_dogfood_propagates_update_failure_even_with_a_clean_doctor(tmp_path):
    home, env = dogfood_home(tmp_path, "print('all good')\n")
    (home / "steadfaste-fleet" / "ops/scripts/fleet-update.sh").write_text("exit 17\n")
    done = subprocess.run(["bash", str(DOGFOOD)], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode != 0
    assert "✓ deploy:" not in done.stdout and "DOGFOOD PASSED" not in done.stdout


def test_a_limit_written_with_a_leading_zero_is_still_a_number(tmp_path):
    """Known-bad: 0900 written as-is is bad JSON (the doctor would skip the whole run) and a bad octal number."""
    home, env = dogfood_home(tmp_path, "print('all good')\n")
    done = subprocess.run(["bash", str(DOGFOOD), "--doctor-only"], capture_output=True, text=True,
                          env={**env, "FLEET_DOGFOOD_LIMIT_S": "0900"}, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "value too great" not in done.stderr
    assert {e["limit"] for e in read_runs(home)} == {900}


# ── fleet-doctor: "Deploy run time" ─────────────────────────────────────────────

@pytest.fixture
def deploy_check(monkeypatch, tmp_path):
    sys.path.insert(0, str(SCRIPTS / "manage"))
    import fleet_doctor.checks as chk
    from fleet_doctor.results import Results
    monkeypatch.setattr(chk, "HOME", tmp_path)
    log = tmp_path / ".steadfaste-fleet" / "state" / "dogfood-runs.jsonl"
    log.parent.mkdir(parents=True)

    def run(events: list[dict] | None):
        if events is not None:
            log.write_text("".join(json.dumps(e) + "\n" for e in events))
        res = Results()
        chk.check_deploy_run_time(res)
        (check,) = [c for c in res.checks if c["name"] == "Deploy run time"]
        return check["status"], check["detail"]

    return run


def a_run(run: str, start: float, phases: dict[str, int], total: int | None, limit: int = 900,
          pid: int = 2 ** 22 + 12345, rc: int = 0, mode: str = "full") -> list[dict]:
    base = {"run": run, "pid": pid, "limit": limit, "mode": mode}
    events = [{**base, "t": start, "ev": "start"}]
    at = start
    for name, seconds in phases.items():
        events.append({**base, "t": at, "ev": "phase", "name": name})
        at += seconds
    if total is not None:
        events.append({**base, "t": start + total, "ev": "end", "rc": rc, "total": total})
    return events


def test_doctor_has_nothing_to_say_before_the_first_run(deploy_check):
    assert deploy_check(None)[0] == "INFO"


def test_doctor_passes_a_run_within_its_limit(deploy_check):
    status, detail = deploy_check(a_run("a", time.time() - 3000, {"pull": 5, "deploy": 300, "doctor": 200}, 505))
    assert status == "PASS" and "505" in detail


def test_doctor_warns_on_the_run_that_took_1313_seconds_and_names_the_phases(deploy_check):
    status, detail = deploy_check(a_run("a", time.time() - 3000, {"pull": 3, "deploy": 900, "doctor": 410}, 1313))
    assert status == "WARN", detail
    assert "1313" in detail and "900" in detail and "deploy 900" in detail and "doctor 410" in detail


def test_doctor_warns_on_a_run_that_started_and_never_finished(deploy_check):
    status, detail = deploy_check(a_run("a", time.time() - 3000, {"pull": 3, "deploy": 900}, None))
    assert status == "WARN" and "did not finish" in detail and "deploy" in detail, detail


def test_doctor_warns_on_a_run_still_going_past_its_limit(deploy_check):
    events = a_run("a", time.time() - 1000, {"pull": 3, "deploy": 900}, None, pid=os.getpid())
    status, detail = deploy_check(events)
    assert status == "WARN" and "still running" in detail and "deploy" in detail, detail


def test_doctor_keeps_reporting_a_slow_run_while_the_next_one_is_under_way(deploy_check):
    """The doctor runs inside every dogfood: the run in progress must not hide the slow one before it."""
    slow = a_run("a", time.time() - 5000, {"pull": 3, "deploy": 900, "doctor": 410}, 1313)
    current = a_run("b", time.time() - 60, {"pull": 3, "deploy": 40}, None, pid=os.getpid())
    status, detail = deploy_check(slow + current)
    assert status == "WARN" and "1313" in detail, detail
    # ...and a later run that finishes in time clears it.
    fine = a_run("b", time.time() - 600, {"pull": 3, "deploy": 300, "doctor": 100}, 403)
    assert deploy_check(slow + fine)[0] == "PASS"


def test_only_a_full_deploy_that_reached_its_doctor_clears_a_slow_run(deploy_check):
    """Known-bad (review of cycle 17540): any newer run that ended in time used to clear the warning."""
    slow = a_run("a", time.time() - 5000, {"pull": 3, "deploy": 900, "doctor": 410}, 1313)
    died_early = a_run("b", time.time() - 900, {"pull": 4}, 4, rc=1)
    doctor_only = a_run("c", time.time() - 600, {"doctor": 90}, 90, mode="doctor-only")
    for later in (died_early, doctor_only, died_early + doctor_only):
        status, detail = deploy_check(slow + later)
        assert status == "WARN" and "1313" in detail, detail
    # A full deploy whose doctor then failed did deploy in time: it clears the warning and shows its exit code.
    failed_doctor = a_run("d", time.time() - 500, {"pull": 3, "deploy": 300, "doctor": 100}, 403, rc=1)
    status, detail = deploy_check(slow + doctor_only + failed_doctor)
    assert status == "PASS" and "exit 1" in detail, detail
    # A doctor-only run that is itself too slow is reported.
    slow_doctor = a_run("e", time.time() - 400, {"doctor": 1000}, 1000, mode="doctor-only")
    status, detail = deploy_check(failed_doctor + slow_doctor)
    assert status == "WARN" and "doctor-only" in detail and "1000" in detail, detail


def test_doctor_reads_past_a_damaged_line(deploy_check, tmp_path):
    log = tmp_path / ".steadfaste-fleet" / "state" / "dogfood-runs.jsonl"
    good = a_run("a", time.time() - 3000, {"doctor": 100}, 100)
    log.write_text("not json\n" + "".join(json.dumps(e) + "\n" for e in good) + '{"half":\n')
    assert deploy_check(None)[0] == "PASS"


def test_the_check_runs_in_every_doctor_mode():
    cli = (SCRIPTS / "manage" / "fleet_doctor" / "cli.py").read_text()
    assert cli.count("check_deploy_run_time") >= 3          # the import, the full list and the quick list


# ── Step times inside the deploy (operator 2026-12-24: a 1,398 s deploy could not say where) ──

def run_steps(tmp_path: Path, body: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run the real _step and _step_report cut from the committed fleet-update.sh."""
    harness = "\n".join([
        "set -euo pipefail",
        '_STEP_LOG="${FLEET_DOGFOOD_RUNS:-}"; _STEP_RUN="${FLEET_DOGFOOD_RUN_ID:-}"',
        '_STEP_NAME=""; _STEP_T0=0; _STEP_TIMES=()',
        bash_function(UPDATE, "_step"),
        bash_function(UPDATE, "_step_report"),
        body,
    ])
    clean = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_DOGFOOD_")}
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=60,
                          env={**clean, **(env or {})})


def test_the_deploy_reports_its_steps_slowest_first(tmp_path):
    # SECONDS is set by hand: a real sleep could put a second boundary inside the 0 s step.
    done = run_steps(tmp_path, 'SECONDS=100; _step "quick one"; _step "slow one"; SECONDS=107; '
                               '_step "middle one"; SECONDS=110; _step_report 0')
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert "Deploy steps, slowest first" in out and "in 3 steps" in out, out
    assert "10s in 3 steps" in out and "7s  slow one" in out and "3s  middle one" in out, out
    assert out.index("slow one") < out.index("middle one"), out
    assert "quick one" not in out and "1 more step(s)" in out, out          # a 0 s step is counted, not listed
    assert "stopped in" not in out


def test_a_failed_deploy_names_the_step_it_stopped_in(tmp_path):
    done = run_steps(tmp_path, '_step "first"; sleep 1; _step "the one that broke"; _step_report 7')
    assert "stopped in: the one that broke (rc=7)" in done.stdout, done.stdout


def test_a_deploy_that_did_nothing_prints_no_step_report(tmp_path):
    done = run_steps(tmp_path, '_step "a"; _step "b"; _step_report 0')
    assert done.returncode == 0 and done.stdout == "", done.stdout + done.stderr


def test_each_step_start_goes_into_the_run_record_only_when_dogfood_asked(tmp_path):
    log = tmp_path / "runs.jsonl"
    body = '_step "skill sync"; _step "cron reconcile"; _step_report 0'
    run_steps(tmp_path, body)                                               # a deploy run by hand: no record
    assert not log.exists()
    done = run_steps(tmp_path, body, {"FLEET_DOGFOOD_RUNS": str(log), "FLEET_DOGFOOD_RUN_ID": "17-42"})
    assert done.returncode == 0, done.stderr
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(e["run"], e["ev"], e["name"]) for e in events] == [("17-42", "step", "skill sync"),
                                                               ("17-42", "step", "cron reconcile")]
    assert all(isinstance(e["t"], int) for e in events)


def test_a_record_that_cannot_be_written_does_not_stop_the_deploy(tmp_path):
    done = run_steps(tmp_path, '_step "a"; echo carried-on',
                     {"FLEET_DOGFOOD_RUNS": str(tmp_path / "no-such-dir" / "runs.jsonl"),
                      "FLEET_DOGFOOD_RUN_ID": "1-1"})
    assert done.returncode == 0 and "carried-on" in done.stdout, done.stdout + done.stderr


def test_the_deploy_marks_its_steps_and_reports_them_on_every_exit():
    import re
    text = UPDATE.read_text()
    main = text[text.index("\nmain() {"):]
    names = re.findall(r'^  _step "([^"]*)"$', main, flags=re.M)
    assert len(names) >= 25, names
    assert len(set(names)) == len(names), "two steps share a name: their times could not be told apart"
    assert all(re.fullmatch(r"[A-Za-z][A-Za-z ]*", n) for n in names), names     # written into JSON as-is
    assert not re.search(r'^\s+_step [^"]', main, flags=re.M), "a step mark without a quoted fixed name"
    # The long stages each have their own mark, and the report runs from the exit trap (failed runs too).
    assert {"copy mapped files", "skill sync", "cron reconcile", "doctor"} <= set(names)
    relock = bash_function(UPDATE, "_relock_enforcement")
    assert "_step_report" in relock and relock.index("_step_report") > relock.index("lock >/dev/null")
    assert relock.rindex("_step_report") > relock.rindex("_clear_deploy_marker")   # display only: it comes last


def test_dogfood_hands_its_run_record_to_the_deploy_and_names_the_step_when_slow(tmp_path):
    """End to end with a stand-in deploy: its step lines land in this run's record, and the notice names it."""
    home, env = dogfood_home(tmp_path, "print('all good')\n")
    stand_in = home / "steadfaste-fleet" / "ops" / "scripts" / "fleet-update.sh"
    stand_in.write_text(
        'printf \'{"run":"%s","t":%s,"ev":"step","name":"skill sync"}\\n\' "$FLEET_DOGFOOD_RUN_ID" "$(date +%s)" '
        '>> "$FLEET_DOGFOOD_RUNS"\nsleep 3\n')
    fake_bin = tmp_path / "bin"                    # the exit trap relocks: it must not touch this host's files
    fake_bin.mkdir()
    for tool in ("hermes-plugin-lock", "sudo"):
        (fake_bin / tool).write_text("#!/bin/sh\nexit 0\n")
        (fake_bin / tool).chmod(0o755)
    done = subprocess.run(["bash", str(DOGFOOD)], capture_output=True, text=True, timeout=120,
                          env={**env, "FLEET_DOGFOOD_LIMIT_S": "1", "PATH": f"{fake_bin}:{env['PATH']}"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "now in: deploy, step: skill sync" in done.stderr, done.stderr
    events = read_runs(home)
    assert len({e["run"] for e in events}) == 1
    assert [(e["ev"], e.get("name")) for e in events] == [
        ("start", None), ("phase", "pull"), ("phase", "deploy"), ("step", "skill sync"),
        ("phase", "doctor"), ("end", None)]


def with_steps(events: list[dict], steps: dict[str, int]) -> list[dict]:
    """Put deploy-step lines after the run's 'deploy' phase line, as fleet-update.sh writes them."""
    at = next(i for i, e in enumerate(events) if e.get("name") == "deploy")
    t = events[at]["t"]
    lines = []
    for name, seconds in steps.items():
        lines.append({"run": events[0]["run"], "t": t, "ev": "step", "name": name})
        t += seconds
    return events[:at + 1] + lines + events[at + 1:]


def test_doctor_names_the_slowest_deploy_steps_of_a_slow_run(deploy_check):
    slow = a_run("a", time.time() - 3000, {"pull": 3, "deploy": 1300, "doctor": 95}, 1398)
    status, detail = deploy_check(with_steps(slow, {"git state": 0, "copy mapped files": 200, "skill sync": 700,
                                                   "cron reconcile": 90, "doctor": 310}))
    assert status == "WARN", detail
    assert "deploy 1300s [slowest steps: skill sync 700s, doctor 310s, copy mapped files 200s]" in detail, detail
    assert "cron reconcile" not in detail and "git state" not in detail      # three, and never a 0 s step


def test_doctor_line_is_unchanged_for_a_run_recorded_without_steps(deploy_check):
    """Records written before step times, and by a deploy that could not write its steps, still read."""
    status, detail = deploy_check(a_run("a", time.time() - 3000, {"pull": 5, "deploy": 300, "doctor": 200}, 505))
    assert status == "PASS" and "deploy 300s," in detail and "slowest" not in detail, detail


def test_doctor_names_the_step_a_deploy_hung_or_died_in(deploy_check):
    died = with_steps(a_run("a", time.time() - 3000, {"pull": 3, "deploy": 900}, None),
                      {"copy mapped files": 20, "skill sync": 880})
    status, detail = deploy_check(died)
    assert status == "WARN" and "stopped in 'deploy, step: skill sync'" in detail, detail
    hung = with_steps(a_run("b", time.time() - 1000, {"pull": 3, "deploy": 900}, None, pid=os.getpid()),
                      {"copy mapped files": 20, "skill sync": 880})
    status, detail = deploy_check(hung)
    assert status == "WARN" and "now in: deploy, step: skill sync" in detail, detail
