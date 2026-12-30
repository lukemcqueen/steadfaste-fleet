#!/usr/bin/env python3
"""orch-weekly-test-audit.py: what got slower, was duplicated or stopped running in the test suite since last week.

The weekly job of the periodic test review (operator 2026-12-30). It runs test-suite-audit.py (next to this file) on a
clean checkout of origin/main, compares the result with the last audit and prints a short message, which the scheduler
delivers. It runs no test, uses no model and changes nothing in the repo; an agent acts on it with the skill
`writing-tests` ("Periodic test review").

Times come from the last full run agent-post-landing-suite.py did on this host (<state>/post-landing/timings.xml). When
there is none, or it is more than MAX_AGE_DAYS old, the message says so. They are each test's own time: shared setup and
clean-up are not in them.

  <state>/test-audit/report.md            the full report of the newest audit
  <state>/test-audit/<YYYY-MM-DD>.json    what the next audit compares with (the last KEEP)

EXIT 0 the audit ran, whatever it found; 1 it could not run (the reason is printed).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HOME = Path(os.environ.get("HOME", str(Path.home())))
DEPLOY = Path(os.environ.get("FLEET_DEPLOY_HOME", str(HOME / ".steadfaste-fleet")))
STATE = Path(os.environ.get("STEADFASTE_STATE_DIR", str(DEPLOY / "state")))
REPO = Path(os.environ.get("FLEET_POST_LANDING_REPO", str(HOME / "steadfaste-fleet")))
SLOW_S = 5.0            # a test at or over this is slow ...
GREW = 1.25             # ... and news when it is new or grew by this factor, so 4.9 s -> 5.1 s is not
FILE_GREW_S = 10.0      # a file is news when it grew by this much and by GREW
MAX_AGE_DAYS = 8
KEEP = 12
SHOW = 5                # lines per kind of finding; the report has all of them


def git(*args: str, cwd: Path = REPO, timeout: int = 300) -> str:
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[-200:]}")
    return done.stdout.strip()


def load_audit():
    spec = importlib.util.spec_from_file_location("test_suite_audit", Path(__file__).with_name("test-suite-audit.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def previous(out: Path, today: str) -> dict:
    """The newest readable snapshot from before today, so a second run on one day compares with the same one."""
    for path in sorted(out.glob("????-??-??.json"), reverse=True):
        if path.stem < today:
            try:
                return dict(json.loads(path.read_text()), date=path.stem)
            except (OSError, ValueError):
                continue
    return {}


def snapshot(result: dict, hard: list[str]) -> dict:
    snap = {"hard": hard, "duplicates": result["duplicate_tests"], "scripts": result["unreferenced_scripts"],
            "test_functions": result["inventory"]["tests"]}
    if result["inventory"]["recorded_tests"]:
        snap["time"] = {"total": result["inventory"]["recorded_seconds"],
                        "tests": {n: round(s, 2) for n, s in result["slowest_tests"] if s >= 1},
                        "files": {n: round(s, 1) for n, s in result["slowest_files"]}}
    return snap


def news(now: dict, before: dict) -> list[tuple[str, list[str]]]:
    """(kind, findings) that the last audit did not have."""
    out = [("Breaks a rule", [h for h in now["hard"] if h not in before["hard"]])]
    t, old = now.get("time"), before.get("time")
    if t and old:
        out.append((f"Now {SLOW_S:.0f} s or more", [
            f"{s:.1f} s ({'was ' + format(old['tests'][n], '.1f') + ' s' if n in old['tests'] else 'was under 1 s or is new'})"
            f" {n}" for n, s in t["tests"].items() if s >= SLOW_S and s >= GREW * old["tests"].get(n, 0)]))
        out.append(("Files that grew", [
            f"{old['files'].get(n, 0):.0f} s -> {s:.0f} s {n}" for n, s in t["files"].items()
            if s - old["files"].get(n, 0) >= FILE_GREW_S and s >= GREW * old["files"].get(n, 0)]))
    known = [set(g) for g in before["duplicates"]]
    out.append(("Same test twice", [" = ".join(g) for g in now["duplicates"] if not any(set(g) <= k for k in known)]))
    out.append(("Test scripts nothing runs", [s for s in now["scripts"] if s not in before["scripts"]]))
    return [(kind, found) for kind, found in out if found]


def message(tip: str, now: dict, before: dict, timing_note: str, report: Path) -> str:
    lines = [f"🧪 Weekly test audit: {os.uname().nodename}, origin/main {tip[:9]}"]
    t, old = now.get("time"), before.get("time")
    if t:
        slow = sum(1 for s in t["tests"].values() if s >= SLOW_S)
        change = f" (last audit {old['total']:.0f} s, {100 * (t['total'] / old['total'] - 1):+.0f}%)" \
            if old and old["total"] else ""
        lines.append(f"Test time {t['total']:.0f} s{change}. {slow} tests take {SLOW_S:.0f} s or more. "
                     f"{now['test_functions']} test functions.")
    if timing_note:
        lines.append(f"⚠️ {timing_note}")
    if not before:
        lines.append(f"First audit: nothing to compare with yet. Standing findings: {len(now['hard'])} broken rules, "
                     f"{len(now['duplicates'])} duplicate groups, {len(now['scripts'])} scripts nothing runs.")
    else:
        found = news(now, before)
        lines.append(f"New since {before['date']}:" if found else f"Nothing new since {before['date']}.")
        for kind, items in found:
            lines.append(f"{kind} ({len(items)}):")
            lines += [f"  - {i}" for i in items[:SHOW]]
            if len(items) > SHOW:
                lines.append(f"  - and {len(items) - SHOW} more")
        if found:
            lines.append("To fix: ask an agent for the periodic test review (skill writing-tests).")
    lines.append(f"Full report: {report}")
    return "\n".join(lines)


def main() -> int:
    audit, out = load_audit(), STATE / "test-audit"
    out.mkdir(parents=True, exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    timings, note = STATE / "post-landing" / "timings.xml", ""
    git("fetch", "-q", "origin", "main")
    tip = git("rev-parse", "--verify", "origin/main^{commit}")
    tree = out / "worktree"

    def clear():
        shutil.rmtree(tree, ignore_errors=True)
        git("worktree", "prune")

    clear()                                                 # what a killed audit left
    try:
        git("worktree", "add", "--detach", str(tree), tip)
        durations, basis = {}, ""
        if not timings.exists():
            note = "No full run has left its timings on this host, so speed was not judged."
        else:
            try:
                durations, basis = audit.load_durations(tree, None, str(timings))
            except (ET.ParseError, ValueError) as exc:
                note = f"The timings of the last full run cannot be read ({exc}), so speed was not judged."
            age = (time.time() - timings.stat().st_mtime) / 86400
            if age > MAX_AGE_DAYS:
                note = note or f"The timings are {age:.0f} days old: no full run has finished on this host since."
        result = audit.audit(tree, durations)
        hard = audit.hard_findings(result, audit.load_allow(tree))
        (out / "report.md").write_text(audit.render(result, basis, 25))
    finally:
        clear()
    before, now = previous(out, today), snapshot(result, hard)
    text = message(tip, now, before, note, out / "report.md")
    if "time" not in now and "time" in before:
        now["time"] = before["time"]                        # so the next audit with timings still has a comparison
    (out / f"{today}.json").write_text(json.dumps(now))
    for old in sorted(out.glob("????-??-??.json"))[:-KEEP]:
        old.unlink(missing_ok=True)
    print(text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"🧪 Weekly test audit could not run on {os.uname().nodename}: {exc}")
        sys.exit(1)
