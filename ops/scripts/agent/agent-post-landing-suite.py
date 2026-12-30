#!/usr/bin/env python3
"""Post-landing full suite: one full test run per new origin/main tip, done by the host and not by a session.

Sessions run the tests their change needs (fleet-test.sh) and the gates read the receipt. What that leaves open is
the combination that actually landed: a full receipt accepted after the base moved, or a test the selector missed.
This job is the cross-check. Design: docs/design/test-receipts.md ("After landing").

  agent-post-landing-suite.py            tick (the scheduled entry, every 10 minutes; returns in seconds)
  agent-post-landing-suite.py run        one run of the current tip, in the foreground (the tick starts this detached)
  agent-post-landing-suite.py status     the newest result, one line

TICK: fetch origin/main; if a run is in progress, or the tip is the one last tested, do nothing. Otherwise start
`run` detached and return, so the scheduler's own timeout never cuts a suite short. Pushes that land during a run
are covered by the next run (it always tests the newest tip), so runs never queue up behind each other.

RUN: holds <state>/post-landing/run.lock (one run per host), checks out the tip in its own worktree under the
state dir (never a session's checkout), runs ops/scripts/quality/full-suite-evidence.sh there (pytest takes its
long-lane slot itself, like any other run), and writes
  <state>/post-landing/result.json     the newest result: tip, status green|red|error, counts, failing tests, times
  <state>/post-landing/history.jsonl   one line per run (the last 200)
  <state>/post-landing/evidence-<tip>.txt
  <state>/post-landing/timings.xml     the time of every test in the newest run that gave a verdict (junit), for the
                                       weekly test audit (orch-weekly-test-audit.py)
Nothing is written into the repo. status `error` means the suite did not produce a verdict (stopped at the lane
cap, crashed, worktree could not be made): it is not green and not a list of failing tests.

RED: the tick prints one alert per red tip (the scheduler delivers a script's output to the operator) and records
one issue in the governance DB (task_events, event_type issue_recorded), so a red main is not only a line in a log.

Runs where the fleet repo is checked out and the fleet venv has pytest. FLEET_POST_LANDING_SUITE=off (environment
or ~/.steadfaste-fleet/agent.env) switches it off for a host; the doctor then reports it as off, not as green.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("HOME", str(Path.home())))
DEPLOY = Path(os.environ.get("FLEET_DEPLOY_HOME", str(HOME / ".steadfaste-fleet")))
RUN_TIMEOUT_S = 3 * 3600      # queue wait + the long lane's own 3,600 s cap; past this the run is stopped as `error`
HISTORY_KEEP = 200
ERROR_RETRY_S = 1800          # a run that gave no verdict is tried again this long after it ended ...
ERROR_ATTEMPTS = 3            # ... up to this many runs for one tip; after that the doctor's WARN stands
ISSUE_ATTEMPTS = 6            # a red main's issue that could not be recorded is tried on this many ticks
TASK_ID = "post-landing-suite"


def repo() -> Path:
    return Path(os.environ.get("FLEET_POST_LANDING_REPO", str(HOME / "steadfaste-fleet")))


def state() -> Path:
    base = Path(os.environ.get("STEADFASTE_STATE_DIR", str(DEPLOY / "state")))
    return base / "post-landing"


def venv_python() -> Path:
    return Path(os.environ.get("FLEET_POST_LANDING_PYTHON", str(DEPLOY / "venv" / "bin" / "python3")))


def _env_file_value(key: str) -> str:
    try:
        for line in (DEPLOY / "agent.env").read_text().splitlines():
            m = re.match(rf"^\s*(?:export\s+)?{re.escape(key)}=(.*)$", line)
            if m:
                return m.group(1).strip().strip("'\"")
    except OSError:
        pass
    return ""


def disabled_reason() -> str:
    """'' when this host should run the suite, else why it does not."""
    flag = (os.environ.get("FLEET_POST_LANDING_SUITE") or _env_file_value("FLEET_POST_LANDING_SUITE")).lower()
    if flag in ("off", "0", "false", "no"):
        return "switched off (FLEET_POST_LANDING_SUITE=off)"
    if not (repo() / ".git").exists():
        return f"no fleet checkout at {repo()}"
    if not venv_python().exists():
        return f"no fleet venv python at {venv_python()}"
    return ""


def git(*args, cwd=None, timeout=120) -> str:
    """stdout, or '' on any failure (a tick must never raise on a broken network or repo)."""
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd or repo()), capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


def run_in_progress() -> bool:
    """True while a `run` holds the lock. The lock is a flock, so a killed run never leaves it held."""
    lock = state() / "run.lock"
    if not lock.exists():
        return False
    try:
        with open(lock, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def current_tip(fetch=True) -> str:
    if fetch:
        git("fetch", "-q", "origin", "main", timeout=90)       # a failed fetch leaves the last known tip
    return git("rev-parse", "--verify", "-q", "origin/main^{commit}")


# ── alert and issue ──────────────────────────────────────────────────────────────────────────────────────────────

def record_issue(text: str) -> str:
    """'' when the issue is recorded, else why it is not."""
    db = DEPLOY / "data" / "loop-governance.db"
    if not db.exists():
        return f"no governance database at {db}"
    try:
        conn = sqlite3.connect(str(db), timeout=10)
        conn.execute("INSERT INTO task_events (task_id, agent, event_type, detail) VALUES (?, ?, 'issue_recorded', ?)",
                     (TASK_ID, os.environ.get("AGENT_NAME") or _env_file_value("AGENT_NAME") or "host",
                      f"(tests) [high] {text}"))
        conn.commit()
        conn.close()
        return ""
    except sqlite3.Error as exc:
        return f"{type(exc).__name__}: {exc}"


def announce_red() -> str:
    """The alert text for a red result nobody was told about yet ('' otherwise). Marks it as told."""
    result = read_json(state() / "result.json")
    if result.get("status") != "red":
        return ""
    failing = result.get("failing") or []
    headline = (f"🔴 main is red: the full suite failed on origin/main {result.get('tip', '')[:9]} "
                f"({result.get('failed', len(failing))} failing; {result.get('summary', '')}).")
    if result.get("announced"):
        # The alert went out; an issue that could not be recorded then is tried again, a bounded number of times.
        tries = int(result.get("issue_attempts") or 1)
        if result.get("issue_recorded") or tries >= ISSUE_ATTEMPTS:
            return ""
        problem = record_issue(headline + " " + ", ".join(failing[:5]))
        result.update(issue_recorded=not problem, issue_error=problem, issue_attempts=tries + 1)
        write_json(state() / "result.json", result)
        return ""
    shown = "\n".join(f"  {t}" for t in failing[:10])
    more = f"\n  … and {len(failing) - 10} more" if len(failing) > 10 else ""
    text = f"{headline}\n{shown}{more}\nEvidence: {result.get('evidence', '')}"
    problem = record_issue(headline + " " + ", ".join(failing[:5]))
    if problem:
        text += f"\nNo issue was recorded for this ({problem}); it is tried again on later ticks."
    result.update(announced=True, issue_recorded=not problem, issue_error=problem, issue_attempts=1)
    write_json(state() / "result.json", result)
    return text


def due(tip: str, last: dict, now: float) -> bool:
    """A tip is run once. One whose run gave no verdict (`error`) is run again, a bounded number of times."""
    if tip != last.get("tip"):
        return True
    return (last.get("status") == "error" and int(last.get("attempts") or 1) < ERROR_ATTEMPTS
            and now - float(last.get("finished") or 0) >= ERROR_RETRY_S)


# ── tick ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def tick() -> int:
    why = disabled_reason()
    if why:
        return 0
    alert = announce_red()
    if alert:
        print(alert)
    if run_in_progress():
        return 0
    tip = current_tip()
    if not tip or not due(tip, read_json(state() / "result.json"), time.time()):
        return 0
    state().mkdir(parents=True, exist_ok=True)
    log = open(state() / "run.log", "ab")
    # Detached, with no pipe back to the scheduler: it captures a job's output and would wait for the whole suite.
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run"], stdin=subprocess.DEVNULL, stdout=log,
                     stderr=log, start_new_session=True, close_fds=True)
    return 0


# ── run ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _remove_worktree(wt: Path) -> None:
    if wt.exists():
        git("worktree", "remove", "--force", str(wt))
        shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune")


def _checkout(wt: Path, tip: str) -> str:
    """'' when the worktree holds exactly the tip's files; otherwise why not. A half-made worktree is never tested:
    its missing files would read as failing tests."""
    try:
        r = subprocess.run(["git", "worktree", "add", "--detach", str(wt), tip], cwd=str(repo()), capture_output=True,
                           text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git worktree add did not finish ({type(exc).__name__})"
    if r.returncode != 0:
        return f"git worktree add exited {r.returncode}: {r.stderr.strip()[-200:]}"
    if git("rev-parse", "HEAD", cwd=wt) != tip:
        return "the worktree is not at the tip"
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=str(wt), capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git status in the worktree did not finish ({type(exc).__name__})"
    if r.returncode != 0 or r.stdout.strip():
        return "the worktree does not match the tip: " + (r.stdout.strip().splitlines() or [r.stderr.strip()])[0][:200]
    return ""


def _suite(wt: Path, evidence: Path, lock=None) -> int | None:
    """Exit status of the evidence script, None when it had to be stopped at RUN_TIMEOUT_S.

    The suite inherits the run lock: it runs in its own session, so it can outlive a killed runner, and while it
    lives no second run may remove the worktree under it."""
    env = dict(os.environ, PATH=f"{venv_python().parent}{os.pathsep}{os.environ.get('PATH', '')}")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "STEADFASTE_HEAVY_PRIORITY"):
        env.pop(key, None)
    env["FLEET_POST_LANDING_EVIDENCE"] = str(evidence)
    env["FULL_SUITE_JUNIT"] = str(state() / "timings.partial.xml")
    cmd = os.environ.get("FLEET_POST_LANDING_COMMAND")        # tests only: a stand-in for the suite
    argv = ["bash", "-c", cmd] if cmd else ["bash", "ops/scripts/quality/full-suite-evidence.sh", str(evidence)]
    proc = subprocess.Popen(argv, cwd=str(wt), env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                            pass_fds=(lock.fileno(),) if lock is not None else ())
    try:
        return proc.wait(timeout=float(os.environ.get("FLEET_POST_LANDING_TIMEOUT_S", RUN_TIMEOUT_S)))
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                break
            try:
                proc.wait(timeout=30)
                break
            except subprocess.TimeoutExpired:
                continue
        return None


def classify(rc: int | None, evidence_text: str) -> dict:
    """green only on exit 0 with a measured result; red only when the evidence names failing tests; everything else
    is `error`."""
    summary = (re.search(r"^measured: (.*)$", evidence_text, re.M) or [None, ""])[1].strip()
    # pytest names a test that failed `FAILED <id>` and a file or fixture that broke `ERROR <id>`: both are red.
    failing = [ln.split(" ", 1)[1].split(" - ")[0].strip()
               for ln in evidence_text.split("Failing tests:", 1)[-1].splitlines()
               if ln.startswith(("FAILED ", "ERROR ")) and ln.split(" ", 1)[1].strip()]
    failing = list(dict.fromkeys(failing))
    if rc == 0 and not failing and summary:
        return {"status": "green", "summary": summary, "failed": 0, "failing": []}
    if rc == 0 and not failing:
        return {"status": "error", "summary": "", "failed": 0, "failing": [],
                "error": "the suite exited 0 but left no measured result (evidence missing or empty)"}
    if failing:
        return {"status": "red", "summary": summary, "failed": len(failing), "failing": failing}
    why = "stopped after the run timeout" if rc is None else f"the suite exited {rc} without naming a failing test"
    return {"status": "error", "summary": summary, "failed": 0, "failing": [], "error": why}


def run() -> int:
    why = disabled_reason()
    if why:
        print(f"post-landing suite: not run: {why}")
        return 0
    state().mkdir(parents=True, exist_ok=True)
    lock = open(state() / "run.lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("post-landing suite: a run is already in progress")
        return 0
    tip = current_tip()
    if not tip:
        print("post-landing suite: origin/main does not resolve")
        return 0
    started = time.time()
    wt = state() / "worktree"
    evidence = state() / f"evidence-{tip[:12]}.txt"
    _remove_worktree(wt)
    last = read_json(state() / "result.json")
    result = {"tip": tip, "started": int(started), "host": os.uname().nodename, "evidence": str(evidence),
              "attempts": int(last.get("attempts") or 1) + 1 if last.get("tip") == tip else 1}
    try:
        problem = _checkout(wt, tip)
        if problem:
            result.update(status="error", error=f"could not check out the tip in a worktree: {problem}", failed=0,
                          failing=[], summary="")
        else:
            evidence.unlink(missing_ok=True)
            partial = state() / "timings.partial.xml"
            partial.unlink(missing_ok=True)
            rc = _suite(wt, evidence, lock)
            try:
                text = evidence.read_text(errors="replace")
            except OSError:
                text = ""
            result.update(classify(rc, text), rc=rc)
            if result["status"] in ("green", "red") and partial.exists():
                os.replace(partial, state() / "timings.xml")
            partial.unlink(missing_ok=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # A run that broke is still written down: with no result the same tip would be started on every tick.
        result.update(status="error", error=f"the run broke: {type(exc).__name__}: {exc}"[:300], failed=0, failing=[],
                      summary="")
    finally:
        _remove_worktree(wt)
    result.update(finished=int(time.time()), duration_s=int(time.time() - started))
    write_json(state() / "result.json", result)
    hist = state() / "history.jsonl"
    lines = hist.read_text().splitlines() if hist.exists() else []
    lines.append(json.dumps({k: result.get(k) for k in ("tip", "status", "failed", "summary", "started", "finished",
                                                        "duration_s", "error")}))
    hist.write_text("\n".join(lines[-HISTORY_KEEP:]) + "\n")
    for old in sorted(state().glob("evidence-*.txt"), key=lambda p: p.stat().st_mtime)[:-20]:
        old.unlink(missing_ok=True)
    print(f"post-landing suite: {result['status']} on {tip[:9]} in {result['duration_s']}s {result.get('summary', '')}")
    return 0


def status() -> int:
    why = disabled_reason()
    result = read_json(state() / "result.json")
    if why:
        print(f"off: {why}")
    elif not result:
        print("no result yet" + (" (a run is in progress)" if run_in_progress() else ""))
    else:
        print(f"{result.get('status')} on {str(result.get('tip'))[:9]}, {result.get('failed', 0)} failing, "
              f"finished {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(result.get('finished', 0)))}"
              + (" (a run is in progress)" if run_in_progress() else ""))
    return 0


def main(argv) -> int:
    mode = argv[1] if len(argv) > 1 else "tick"
    if mode == "tick":
        return tick()
    if mode == "run":
        return run()
    if mode == "status":
        return status()
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
