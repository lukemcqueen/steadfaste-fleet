"""The post-landing job runs one full suite per new origin/main tip and says so when main is red.

Everything runs against a throwaway origin, checkout, state dir and governance DB; the suite itself is a stand-in
command (FLEET_POST_LANDING_COMMAND), so no test here starts a real suite.
"""
import fcntl
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "scripts" / "agent" / "agent-post-landing-suite.py"

GREEN = "printf 'measured: 3 passed in 1s\\nfailures: 0\\n\\nFailing tests: none\\n' > \"$FLEET_POST_LANDING_EVIDENCE\""
RED = ("printf 'measured: 1 failed, 2 passed in 1s\\nfailures: 1\\n\\nFailing tests:\\n"
       "FAILED tests/test_x.py::test_y - AssertionError: boom\\n' > \"$FLEET_POST_LANDING_EVIDENCE\"; exit 1")


class Box:
    def __init__(self, tmp):
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.repo = tmp / "fleet"
        self.state = tmp / "state"
        self.deploy = tmp / "deploy"
        (self.deploy / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(self.deploy / "data" / "loop-governance.db"))
        conn.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, agent TEXT, event_type TEXT, "
                     "detail TEXT)")
        conn.commit()
        conn.close()
        self.env = dict(os.environ, HOME=str(tmp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_EMAIL="t@example.com", STEADFASTE_STATE_DIR=str(self.state),
                        FLEET_DEPLOY_HOME=str(self.deploy), FLEET_POST_LANDING_REPO=str(self.repo),
                        FLEET_POST_LANDING_PYTHON=sys.executable, FLEET_POST_LANDING_COMMAND=GREEN,
                        AGENT_NAME="tester")
        self.env.pop("FLEET_POST_LANDING_SUITE", None)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], env=self.env, check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], env=self.env, check=True)
        self.git("remote", "add", "origin", str(self.origin))
        self.land("README.md", "one\n")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def land(self, name, text):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", f"add {name}")
        self.git("push", "-q", "origin", "HEAD:main")
        return self.git("rev-parse", "HEAD")

    def call(self, mode, **env):
        done = subprocess.run([sys.executable, str(SCRIPT), mode], env=dict(self.env, **env), capture_output=True,
                              text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        return done.stdout

    @property
    def result(self):
        f = self.state / "post-landing" / "result.json"
        return json.loads(f.read_text()) if f.exists() else {}

    @property
    def history(self):
        f = self.state / "post-landing" / "history.jsonl"
        return [json.loads(ln) for ln in f.read_text().splitlines()] if f.exists() else []

    def wait_for(self, tip, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            if self.result.get("tip") == tip:
                return self.result
            time.sleep(0.2)
        raise AssertionError(f"no result for {tip}: {self.result}")

    def issues(self):
        conn = sqlite3.connect(str(self.deploy / "data" / "loop-governance.db"))
        rows = conn.execute("SELECT task_id, agent, event_type, detail FROM task_events").fetchall()
        conn.close()
        return rows


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_a_tick_tests_a_new_tip_once_in_its_own_worktree(box):
    tip = box.git("rev-parse", "HEAD")
    assert box.call("tick") == ""                       # returns at once; the run is detached
    result = box.wait_for(tip)
    assert result["status"] == "green" and result["summary"] == "3 passed in 1s" and result["failing"] == []
    assert not (box.state / "post-landing" / "worktree").exists()
    assert box.git("worktree", "list").count("\n") == 0, "the run's worktree must be gone"
    assert box.git("status", "--porcelain") == "", "nothing is written into the checkout"
    box.call("tick")
    time.sleep(1)
    assert len(box.history) == 1, "the same tip is not tested twice"
    assert box.call("status").startswith("green on " + tip[:9])


def test_known_bad_a_red_main_is_announced_once_and_recorded_as_an_issue(box):
    tip = box.git("rev-parse", "HEAD")
    box.call("run", FLEET_POST_LANDING_COMMAND=RED)
    assert box.result["status"] == "red" and box.result["failing"] == ["tests/test_x.py::test_y"]
    out = box.call("tick")
    assert "main is red" in out and tip[:9] in out and "tests/test_x.py::test_y" in out, out
    (issue,) = box.issues()
    assert issue[0] == "post-landing-suite" and issue[2] == "issue_recorded" and tip[:9] in issue[3]
    assert box.call("tick") == "", "one alert per red tip"
    assert len(box.issues()) == 1


def test_known_bad_a_run_without_a_verdict_is_an_error_not_green_and_not_red(box):
    box.call("run", FLEET_POST_LANDING_COMMAND="exit 124")
    assert box.result["status"] == "error" and "exited 124" in box.result["error"]
    assert box.call("tick") == "" and box.issues() == []
    box.call("run", FLEET_POST_LANDING_COMMAND="sleep 60", FLEET_POST_LANDING_TIMEOUT_S="1")
    assert box.result["status"] == "error" and "timeout" in box.result["error"]


def test_known_bad_exit_0_without_a_measured_result_is_not_green(box):
    for command in ("true", ': > "$FLEET_POST_LANDING_EVIDENCE"',
                    "printf 'Failing tests: none\\n' > \"$FLEET_POST_LANDING_EVIDENCE\""):
        box.call("run", FLEET_POST_LANDING_COMMAND=command)
        assert box.result["status"] == "error" and "no measured result" in box.result["error"], (command, box.result)


def test_known_bad_a_tip_that_cannot_be_checked_out_whole_is_not_tested(box):
    """A worktree missing a file would turn into failing tests, so the suite must not start on one."""
    marker = box.tmp / "suite-ran"
    hook = box.repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nrm -f README.md\n")              # the checkout ends with a file missing
    hook.chmod(0o755)
    box.call("run", FLEET_POST_LANDING_COMMAND=f"touch {marker}; {GREEN}")
    assert box.result["status"] == "error" and "does not match the tip" in box.result["error"], box.result
    assert not marker.exists(), "the suite ran on a partial tree"
    hook.write_text("#!/bin/sh\nexit 1\n")                       # and one git itself reports as failed
    box.call("run", FLEET_POST_LANDING_COMMAND=f"touch {marker}; {GREEN}")
    assert box.result["status"] == "error" and "worktree add exited" in box.result["error"], box.result
    assert not marker.exists()
    hook.unlink()
    box.call("run", FLEET_POST_LANDING_COMMAND=f"touch {marker}; {GREEN}")
    assert box.result["status"] == "green" and marker.exists()


def test_known_bad_a_run_without_a_verdict_is_tried_again_but_not_for_ever(box):
    mod = _module()
    tip, now = "a" * 40, 10_000_000.0
    error = {"tip": tip, "status": "error", "finished": now - mod.ERROR_RETRY_S, "attempts": 1}
    assert mod.due("b" * 40, error, now), "a new tip is always due"
    assert mod.due(tip, error, now), "an error is retried once the wait is over"
    assert not mod.due(tip, dict(error, finished=now - mod.ERROR_RETRY_S + 60), now), "not before the wait is over"
    assert not mod.due(tip, dict(error, attempts=mod.ERROR_ATTEMPTS), now), "and not past the attempt limit"
    for verdict in ("green", "red"):
        assert not mod.due(tip, dict(error, status=verdict), now), "a tip with a verdict is never run again"
    # End to end: the error is recorded with its attempt number, and a tick after the wait runs the tip again.
    real = box.git("rev-parse", "HEAD")
    box.call("run", FLEET_POST_LANDING_COMMAND="exit 124")
    assert box.result["status"] == "error" and box.result["attempts"] == 1
    box.call("tick")
    time.sleep(1)
    assert len(box.history) == 1, "no retry before the wait is over"
    f = box.state / "post-landing" / "result.json"
    f.write_text(json.dumps(dict(box.result, finished=int(time.time()) - mod.ERROR_RETRY_S - 5)))
    box.call("tick")
    end = time.time() + 60
    while time.time() < end and len(box.history) < 2:
        time.sleep(0.2)
    assert len(box.history) == 2 and box.result["tip"] == real and box.result["status"] == "green"
    assert box.result["attempts"] == 2


def test_pushes_that_land_during_a_run_are_covered_by_one_later_run(box):
    lock = box.state / "post-landing" / "run.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)                  # a run is in progress
        box.land("a.txt", "a\n")
        box.call("tick")
        newest = box.land("b.txt", "b\n")
        box.call("tick")
        time.sleep(1)
        assert box.history == [], "nothing starts while a run holds the lock"
        assert "a run is already in progress" in box.call("run")
    box.call("tick")
    box.wait_for(newest)
    assert [h["tip"] for h in box.history] == [newest], "one run, of the newest tip"


def test_the_off_switch_and_a_host_without_the_repo_do_nothing(box):
    assert box.call("tick", FLEET_POST_LANDING_SUITE="off") == ""
    assert box.call("status", FLEET_POST_LANDING_SUITE="off").startswith("off: switched off")
    assert box.call("tick", FLEET_POST_LANDING_REPO=str(box.tmp / "nope")) == ""
    time.sleep(0.5)
    assert box.history == []
    (box.deploy / "agent.env").write_text("FLEET_POST_LANDING_SUITE=off\n")
    assert box.call("status").startswith("off: switched off")


def _module():
    spec = importlib.util.spec_from_file_location("post_landing", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_classify_calls_a_run_green_only_with_exit_0_and_no_failing_test():
    mod = _module()
    assert mod.classify(0, "")["status"] == "error" and mod.classify(0, "Failing tests: none\n")["status"] == "error"
    assert mod.classify(0, "measured: 9 passed\n\nFailing tests: none\n")["status"] == "green"
    assert mod.classify(1, "measured: 9 passed\n\nFailing tests: none\n")["status"] == "error"
    assert mod.classify(None, "")["status"] == "error"
    red = mod.classify(1, "Tail of the run:\nFAILED tests/a.py::t - x\n\nFailing tests:\nFAILED tests/a.py::t - x\n"
                          "FAILED tests/b.py::u\n")
    assert red["status"] == "red" and red["failing"] == ["tests/a.py::t", "tests/b.py::u"]
    assert mod.classify(0, "Failing tests:\nFAILED tests/a.py::t\n")["status"] == "red"


def test_known_bad_a_file_that_cannot_be_collected_makes_main_red():
    """pytest reports a test file that does not import as `ERROR <path>`, with no FAILED line."""
    mod = _module()
    red = mod.classify(2, "measured: 1 error in 1s\n\nFailing tests:\nERROR tests/a.py - ImportError: x\n"
                          "FAILED tests/b.py::u - y\n")
    assert red["status"] == "red" and red["failing"] == ["tests/a.py", "tests/b.py::u"]
    assert mod.classify(0, "measured: 1 error\n\nFailing tests:\nERROR tests/a.py\n")["status"] == "red"


def test_known_bad_an_issue_that_could_not_be_recorded_is_said_and_tried_again(box):
    db = box.deploy / "data" / "loop-governance.db"
    aside = db.with_name("aside.db")
    db.rename(aside)
    box.call("run", FLEET_POST_LANDING_COMMAND=RED)
    out = box.call("tick")
    assert "main is red" in out and "No issue was recorded" in out and "no governance database" in out, out
    assert box.result["issue_recorded"] is False
    assert box.call("tick") == "", "the alert itself goes out once"
    aside.rename(db)
    assert box.call("tick") == ""
    assert len(box.issues()) == 1 and box.result["issue_recorded"] is True
    box.call("tick")
    assert len(box.issues()) == 1, "recorded once"


def test_known_bad_an_issue_that_never_records_is_not_tried_for_ever(box):
    (box.deploy / "data" / "loop-governance.db").unlink()
    box.call("run", FLEET_POST_LANDING_COMMAND=RED)
    mod = _module()
    for _ in range(mod.ISSUE_ATTEMPTS + 3):
        box.call("tick")
    assert box.result["issue_attempts"] == mod.ISSUE_ATTEMPTS and box.result["issue_recorded"] is False


def test_known_bad_evidence_that_is_not_text_still_leaves_a_result(box):
    """Without a result the same tip would be started again on every tick."""
    tip = box.git("rev-parse", "HEAD")
    box.call("run", FLEET_POST_LANDING_COMMAND="printf '\\377\\376 measured\\n' > \"$FLEET_POST_LANDING_EVIDENCE\"; exit 1")
    assert box.result["tip"] == tip and box.result["status"] == "error", box.result


def test_known_bad_a_run_that_breaks_still_leaves_a_result(box, monkeypatch):
    for key, value in box.env.items():
        monkeypatch.setenv(key, value)
    mod = _module()
    monkeypatch.setattr(mod, "DEPLOY", box.deploy)

    def broken(wt, evidence, lock=None):
        raise OSError("cannot start the suite")
    monkeypatch.setattr(mod, "_suite", broken)
    assert mod.run() == 0
    assert box.result["status"] == "error" and "cannot start the suite" in box.result["error"], box.result
    assert not (box.state / "post-landing" / "worktree").exists()


def test_known_bad_a_suite_that_outlives_its_killed_runner_keeps_the_run_lock(box, monkeypatch):
    """Otherwise the next tick starts a second run, which removes the worktree the first suite is still using."""
    for key, value in box.env.items():
        monkeypatch.setenv(key, value)
    mod = _module()
    marker, finish = box.tmp / "suite-started", box.tmp / "suite-may-end"
    env = dict(box.env, FLEET_POST_LANDING_COMMAND=
               f"touch {marker}; i=0; while [ ! -e {finish} ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done")
    runner = subprocess.Popen([sys.executable, str(SCRIPT), "run"], env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.1)
    assert marker.exists(), "the stand-in suite never started"
    runner.kill()
    runner.wait()
    assert mod.run_in_progress(), "the suite is still running, so the lock must still be held"
    box.call("tick")
    assert not (box.state / "post-landing" / "result.json").exists(), "no second run while the first suite lives"
    finish.touch()
    deadline = time.time() + 30
    while mod.run_in_progress() and time.time() < deadline:
        time.sleep(0.2)
    assert not mod.run_in_progress(), "the lock is free once the suite has ended"


def test_the_timings_of_a_run_with_a_verdict_are_kept(box):
    timings = box.state / "post-landing" / "timings.xml"
    box.call("run", FLEET_POST_LANDING_COMMAND=RED.replace("exit 1", 'echo first > "$FULL_SUITE_JUNIT"; exit 1'))
    assert box.result["status"] == "red" and timings.read_text() == "first\n"
    box.land("a.txt", "a")
    box.call("run", FLEET_POST_LANDING_COMMAND='echo half > "$FULL_SUITE_JUNIT"; exit 1')
    assert box.result["status"] == "error" and timings.read_text() == "first\n", "a run cut short does not replace them"
    assert not list(timings.parent.glob("*.partial.xml"))


def test_the_job_is_scheduled_and_deployed():
    manifest = (REPO / "ops" / "install" / "cron-manifest.yaml").read_text()
    block = manifest.split("- name: agent-post-landing-suite\n", 1)[1].split("\n- name: ", 1)[0]
    assert "script: agent-post-landing-suite.py" in block and "no_agent: true" in block
    assert "deliver: origin" in block, "a red main must reach the operator, not a local file"
    update = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert 'register "ops/scripts/agent/agent-post-landing-suite.py"' in update
    assert "agent-post-landing-suite" in (REPO / "docs" / "cron-schedules.md").read_text()
