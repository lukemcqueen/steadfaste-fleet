#!/usr/bin/env python3
"""Doctor checks for how tests run on this host (docs/design/test-receipts.md).

A stdlib-only leaf module (no relative imports), so a test can load it alone. Four results:

  Main suite after landing   FAIL when the newest post-landing result is red. WARN when the run gave no verdict,
                             when no result exists though the job is deployed, or when the result is more than
                             20 commits, or more than 24 h and at least one commit, behind origin/main.
  Capped full runs           FAIL when two or more long-lane jobs were stopped at the lane cap in 24 h (the suite
                             no longer fits its hour; raising the cap is not the fix), WARN on one.
  Test receipt gates         FAIL when the validator or selector is not deployed, the validator does not run, or
                             a deployed gate (pre-push, close) does not call it. The detail shows the mode and
                             what the gates decided over 7 days. WARN when a gate has logged 20 decisions in
                             observe mode: read them and enforce it, or fix what they show.
  Private test slot pools    WARN when a repo on this host still starts tests behind its own load guard or slot
                             pool instead of the host scheduler (heavy-slot.py). A heuristic: see PRIVATE_POOL.

The wait limits per lane (p95 over 24 h) are reported by `Heavy-job slot guard` in checks.py, from the same ledger.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DAY = 86400
BEHIND_COMMITS = 20
OBSERVE_ENOUGH = 20        # observe-mode decisions after which a gate that still refuses nothing is a WARN
SCAN_BUDGET_S = 20
SCAN_DEPTH = 3
SKIP_DIRS = {"Library", "Applications", "Desktop", "Documents", "Downloads", "Movies", "Music", "Pictures",
             "Public", "node_modules", "__MACOSX"}
FIX_DEPLOY = "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"

# A private pool, as the four guards this replaced were written: the file reads the host's load or takes a lock,
# talks about a slot or a load guard, and has a path that gives up. A file that names heavy-slot.py is a caller
# of the host scheduler and is not reported, and neither is a test file.
PRIVATE_POOL = (r"getloadavg|LOAD_GUARD|flock", r"slot|load[ _-]?guard", r"refus|gave up|give up|too busy|timed out wait")
POOL_PATHSPECS = ("*.py", "*.sh", "*.rb", "bin/*", "scripts/*", ":!tests/*", ":!test/*", ":!spec/*", ":!*/tests/*",
                  ":!docs/*", ":!*.md")


def home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home())))


def deploy() -> Path:
    return Path(os.environ.get("FLEET_DEPLOY_HOME", str(home() / ".steadfaste-fleet")))


def state() -> Path:
    return Path(os.environ.get("STEADFASTE_STATE_DIR", str(deploy() / "state")))


def fleet_repo() -> Path:
    return Path(os.environ.get("FLEET_POST_LANDING_REPO", str(home() / "steadfaste-fleet")))


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _jsonl(path: Path) -> list:
    rows = []
    try:
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        pass
    return rows


def _run(argv, cwd=None, timeout=20):
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _age(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds < 2 * DAY else f"{seconds / DAY:.0f} d"


# ── main suite after landing ─────────────────────────────────────────────────────────────────────────────────────

def check_post_landing_suite(res) -> None:
    name = "Main suite after landing"
    script = deploy() / "scripts" / "agent-post-landing-suite.py"
    if not script.exists():
        res.add(name, "FAIL", f"the post-landing job is not deployed ({script})", FIX_DEPLOY)
        return
    said = _run([sys.executable, str(script), "status"])
    line = (said.stdout.strip() if said else "")
    if line.startswith("off:"):
        res.add(name, "INFO", f"not run on this host: {line[4:].strip()}")
        return
    result = _json(state() / "post-landing" / "result.json")
    running = "a run is in progress" in line
    if not result:
        fresh = time.time() - script.stat().st_mtime < 3 * 3600
        res.add(name, "INFO" if (running or fresh) else "WARN",
                "no result yet" + (" (a run is in progress)" if running else ""),
                "" if (running or fresh) else f"Run: python3 {script} run   (log: {state() / 'post-landing' / 'run.log'})")
        return
    tip, status = str(result.get("tip", "")), result.get("status")
    age = time.time() - float(result.get("finished") or 0)
    week = [h for h in _jsonl(state() / "post-landing" / "history.jsonl") if h.get("finished", 0) > time.time() - 7 * DAY]
    reds = sum(1 for h in week if h.get("status") == "red")
    tail = f"; 7 days: {len(week)} runs, {reds} red" + ("; a run is in progress" if running else "")
    if status == "red":
        failing = result.get("failing") or []
        res.add(name, "FAIL", f"main is red at {tip[:9]}: {len(failing)} failing ({', '.join(failing[:3])}"
                              f"{', …' if len(failing) > 3 else ''}){tail}",
                f"Read {result.get('evidence', '')} and fix or revert; the next landing is tested again.")
        return
    if status != "green":
        res.add(name, "WARN", f"the run at {tip[:9]} gave no verdict: {result.get('error', status)}{tail}",
                f"Read {state() / 'post-landing' / 'run.log'}")
        return
    behind = _run(["git", "rev-list", "--count", f"{tip}..origin/main"], cwd=str(fleet_repo()))
    try:
        n = int(behind.stdout.strip()) if behind and behind.returncode == 0 else None
    except ValueError:
        n = None
    if n is None:
        res.add(name, "WARN", f"green at {tip[:9]}, but that commit cannot be compared with origin/main{tail}")
    elif n > BEHIND_COMMITS or (n > 0 and age > DAY):
        res.add(name, "WARN", f"green at {tip[:9]}, which is {n} commits and {_age(age)} behind origin/main{tail}",
                f"Run: python3 {script} status   (log: {state() / 'post-landing' / 'run.log'})")
    else:
        res.add(name, "PASS", f"green at {tip[:9]} ({result.get('summary', '')}), {n} commits behind{tail}")


# ── capped full runs ─────────────────────────────────────────────────────────────────────────────────────────────

def _repo_identity(path: str) -> str:
    """Same rule as heavy-slot.py repo_identity (a test pins that the two agree): the origin URL's last part, else
    the directory holding the git dir."""
    def git(*args: str) -> str:
        ran = _run(["git", *args], cwd=path)
        return ran.stdout.strip() if ran is not None and ran.returncode == 0 else ""
    url = git("config", "--get", "remote.origin.url").rstrip("/")
    name = url.replace(":", "/").rsplit("/", 1)[-1].removesuffix(".git") if url else ""
    if name:
        return name
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return ""
    p = Path(common)
    return (p.parent.name if p.name == ".git" else p.name.removesuffix(".git")) or ""


IN_TIME = 0.8   # a rerun that held its slot for at most this share of its cap shows the job fits


def _in_time(row) -> bool:
    """A finished long-lane run that fit well inside its cap. Anything unreadable does not count (fail closed)."""
    held, cap = row.get("held_s"), row.get("cap")
    ok = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    return bool(row.get("lane") == "long" and row.get("outcome") == "ran" and ok(held) and ok(cap)
                and cap > 0 and held <= IN_TIME * cap)


def _cap_episodes(rows, caps):
    """Group this repo's capped rows into episodes per job (label + repo): a run of caps with no finished run of
    that job between them. Each episode is (job, [capped rows], bounding run or None). A finished run ends an episode,
    so cap, ran, cap, ran is two episodes however well the reruns went."""
    jobs: dict = {}
    for i, e in enumerate(rows):
        if e.get("lane") == "long" and e.get("outcome") in ("capped", "ran"):
            jobs.setdefault((str(e.get("label")), e.get("repo") or ""), []).append((e.get("ts", 0), i, e))
    wanted = {id(e) for e in caps}
    episodes = []
    for job, items in jobs.items():
        current = None
        for _ts, _i, e in sorted(items, key=lambda t: t[:2]):
            if e.get("outcome") == "capped":
                if id(e) in wanted:
                    if current is None:
                        current = (job, [], None)
                        episodes.append(current)
                    current[1].append(e)
            elif current is not None:
                episodes[-1] = (job, current[1], e)
                current = None
    return episodes


def check_capped_full_runs(res) -> None:
    """A capped suite blocks the push only when it is this repo's, or when nobody can say whose it is (a row with no
    repo, or a blank one, still counts: fail closed). A row that names another repo is reported but only warns.
    A burst of caps that the same job later finished inside its cap (a finished run held at most IN_TIME of the cap,
    same label and repo) is one cleared episode and does not fail. Two or more episodes of one job in 24 h always
    fail, cleared or not, so a suite that caps every other run cannot pass."""
    name = "Capped full runs"
    slot_dir = Path(os.environ.get("STEADFASTE_HEAVY_SLOT_DIR", str(state() / "heavy-slots")))
    since = time.time() - DAY
    rows = _jsonl(slot_dir / "ledger.jsonl")
    capped = [e for e in rows
              if e.get("lane") == "long" and e.get("outcome") == "capped" and e.get("ts", 0) >= since]
    if not capped:
        res.add(name, "PASS", "no long-lane job was stopped at the cap in 24 h")
        return
    mine = _repo_identity(str(fleet_repo()))
    counting = [e for e in capped if not e.get("repo") or not mine or e.get("repo") == mine]
    foreign = [e for e in capped if e not in counting]
    episodes = _cap_episodes(rows, counting)
    cleared = [x for x in episodes if x[2] is not None and _in_time(x[2])]
    uncleared = [e for x in episodes if x not in cleared for e in x[1]]
    per_job: dict = {}
    for job, _caps, _bound in episodes:
        per_job[job] = per_job.get(job, 0) + 1
    repeating = sorted(job[0] for job, n in per_job.items() if n >= 2)
    labels = ", ".join(sorted({str(e.get("label", "?")) for e in counting}))
    other = ""
    if foreign:
        repos = ", ".join(sorted({str(e.get("repo")) for e in foreign}))
        other = f"; {len(foreign)} more belong to another repo ({repos}) and do not block this one"
    later = "; ".join(f"{len(c)} stopped at the cap; the same job ({b.get('label')}) later finished in time "
                      f"(held {b.get('held_s'):g} s of {b.get('cap'):g} s)" for _j, c, b in cleared)
    if len(uncleared) >= 2 or repeating:
        why = (f"{len(uncleared)} long-lane job(s) stopped at the lane cap in 24 h ({labels})" if len(uncleared) >= 2
               else f"{', '.join(repeating)} was stopped at the lane cap in {max(per_job.values())} separate runs in 24 h")
        res.add(name, "FAIL", f"{why}{other}",
                "First check whether the host was overloaded (python3 ~/.steadfaste-fleet/scripts/lib/heavy-slot.py "
                "status shows load and the last waits) and re-run the job. If it is stopped again on a quiet host, "
                "the suite no longer fits its cap: make the tests faster or split them. Do not raise the cap.")
    elif uncleared:
        res.add(name, "WARN", f"{len(capped)} long-lane job(s) stopped at the lane cap in 24 h ({labels}){other}",
                "Check whether the host was overloaded and re-run. If it is stopped again, the owner of that suite "
                "should make it faster or split it. Do not raise the cap.")
    elif foreign:
        repos = ", ".join(sorted({str(e.get("repo")) for e in foreign}))
        res.add(name, "WARN", f"{len(capped)} long-lane job(s) stopped at the lane cap in 24 h ({repos}){other}"
                              + (f"; {later}" if later else ""),
                "The owner of that suite should make it faster or split it. Do not raise the cap.")
    else:
        res.add(name, "PASS", later or "no capped job counts")


# ── receipt gates ────────────────────────────────────────────────────────────────────────────────────────────────

def check_test_receipt_gates(res) -> None:
    name = "Test receipt gates"
    lib = deploy() / "scripts" / "lib"
    validator, selector = lib / "test-receipt-check.py", lib / "test-select.py"
    for path in (validator, selector):
        if not path.exists():
            res.add(name, "FAIL", f"not deployed: {path}", FIX_DEPLOY)
            return
    ran = _run([sys.executable, str(validator)])
    if ran is None or ran.returncode != 2 or "test-receipt-check.py gate" not in ran.stdout + ran.stderr:
        res.add(name, "FAIL", "the deployed validator does not run "
                              f"(exit {ran.returncode if ran else 'none'}); the gates would skip their check", FIX_DEPLOY)
        return
    callers = {"pre-push": deploy() / "scripts" / "pre-push-pull",
               "close": deploy() / "tools" / "loop-governance" / "loop-gov-mcp.py"}
    for gate, path in callers.items():
        try:
            wired = "test-receipt-check.py" in path.read_text(errors="replace")
        except OSError:
            wired = False
        if not wired:
            res.add(name, "FAIL", f"the deployed {gate} gate does not read test receipts ({path})", FIX_DEPLOY)
            return
    text = validator.read_text(errors="replace")
    modes = {g: ("enforce" if re.search(rf'"{g}":\s*True', text) else "observe") for g in ("push", "close")}
    since = time.time() - 7 * DAY
    counts: dict = {}
    log = state() / "test-receipts" / "gate-log.jsonl"
    rows = _jsonl(log)
    for row in rows:
        if _epoch(row.get("ts")) >= since:
            key = f"{row.get('gate')} {row.get('outcome')}"
            counts[key] = counts.get(key, 0) + 1
    seen = ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no gate decision logged"
    detail = (f"validator and selector deployed and wired; push: {modes['push']}, close: {modes['close']}; "
              f"7 days: {seen}")
    for gate, mode in modes.items():
        observed = sum(1 for r in rows if r.get("gate") == gate and r.get("mode") == "observe")
        if mode == "observe" and observed >= OBSERVE_ENOUGH:
            res.add(name, "WARN", f"the {gate} gate has logged {observed} decisions in observe mode and still "
                                  f"refuses nothing; {detail}",
                    f"Read {log}: when its would-refuse lines are right, enforce the gate (ENFORCE in "
                    "ops/scripts/lib/test-receipt-check.py, a reviewed change); when one is wrong, fix that first.")
            return
    res.add(name, "PASS", detail)


def _epoch(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        import calendar
        return float(calendar.timegm(time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


# ── private pools ────────────────────────────────────────────────────────────────────────────────────────────────

def host_repos() -> list:
    """Main checkouts under the home directory, to SCAN_DEPTH levels (a linked worktree mirrors one, so it is
    skipped; so are hidden and system directories)."""
    found, level = [], [home()]
    for _ in range(SCAN_DEPTH):
        nxt = []
        for parent in level:
            try:
                children = sorted(p for p in parent.iterdir() if p.is_dir() and not p.is_symlink())
            except OSError:
                continue
            for child in children:
                if child.name.startswith(".") or child.name in SKIP_DIRS:
                    continue
                if (child / ".git").is_dir():
                    found.append(child)
                elif not (child / ".git").exists():
                    nxt.append(child)
        level = nxt
    return found


def private_pool_files(repo: Path, deadline: float) -> list:
    """Tracked files in `repo` that look like a private pool (every PRIVATE_POOL pattern, and no heavy-slot)."""
    hits = None
    for pattern in PRIVATE_POOL:
        left = deadline - time.time()
        if left <= 0:
            return []
        out = _run(["git", "grep", "-lIiE", pattern, "--", *POOL_PATHSPECS], cwd=str(repo), timeout=max(1, min(5, left)))
        files = set(out.stdout.splitlines()) if out and out.returncode == 0 else set()
        hits = files if hits is None else hits & files
        if not hits:
            return []
    out = _run(["git", "grep", "-lI", "heavy-slot", "--", *sorted(hits)], cwd=str(repo), timeout=5)
    callers = set(out.stdout.splitlines()) if out and out.returncode == 0 else set()
    return sorted(hits - callers)


def check_private_slot_pools(res) -> None:
    name = "Private test slot pools"
    deadline, flagged, scanned = time.time() + SCAN_BUDGET_S, [], 0
    repos = host_repos()
    for repo in repos:
        if time.time() >= deadline:
            break
        scanned += 1
        if repo.resolve() == fleet_repo().resolve():
            continue                     # the scheduler's own repo: its guard is the one the others must use
        files = private_pool_files(repo, deadline)
        if files:
            flagged.append(f"{repo.name} ({', '.join(files[:2])}{', …' if len(files) > 2 else ''})")
    partial = "" if scanned == len(repos) else f" (time ran out after {scanned} of {len(repos)} repos)"
    if flagged:
        res.add(name, "WARN", f"{len(flagged)} repo(s) may still gate tests on their own pool or load guard: "
                              + "; ".join(flagged[:6]) + partial,
                "Start the job with ~/.steadfaste-fleet/scripts/lib/heavy-slot.py run … and delete the private "
                "wait-then-refuse path (docs/design/test-receipts.md).")
    else:
        res.add(name, "PASS", f"{scanned} repos scanned; none has its own test slot pool" + partial)


def check_test_lanes(res) -> None:
    for check in (check_post_landing_suite, check_capped_full_runs, check_test_receipt_gates,
                  check_private_slot_pools):
        try:
            check(res)
        except Exception as exc:        # one broken read must not hide the other results
            res.add(check.__name__, "WARN", f"check crashed: {type(exc).__name__}: {exc}")
