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


def run_copy_file(tmp_path: Path, src: Path, dest: Path) -> subprocess.CompletedProcess:
    """Run the real copy_file (and the helper it uses) cut from the committed script."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    text = UPDATE.read_text()
    helper = bash_function(UPDATE, "_install_over") if "\n_install_over() {" in text else ""
    harness = "\n".join([
        "set -euo pipefail",
        f"REPO_DIR={str(src.parent)!r}; STATE_DIR={str(state)!r}; FLEET_DEPLOY_HOME={str(tmp_path / 'deploy')!r}",
        "DRY_RUN=false; COPIED=0",
        'warn() { echo "WARN: $*" >&2; }',
        '_fleet_label() { echo "com.fleet.$1"; }',
        helper,
        bash_function(UPDATE, "copy_file"),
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
