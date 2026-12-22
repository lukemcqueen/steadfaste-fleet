#!/usr/bin/env python3
"""Fleet eval mode CLI: `init` and `summarize` for an arena eval root.

    <python> -I eval_mode.py init <root> --governed-repo <workspace> [--deploy-home P]
    <python> -I eval_mode.py summarize <root>

Contract (docs/design/eval-mode.md, sections 1, 2, 5), restated here so this file stands alone:

* STDLIB ONLY and standalone. It must not import loop-gov-mcp.py (that module creates
  ~/.steadfaste-fleet/logs at import) nor anything from a deployed fleet_lib.
* `init` refuses (exit 2, one stderr line) a root that is not an existing EMPTY directory, a root that is
  not the realpath of $FLEET_EVAL_ROOT, a root, or governed repo, under <passwd home>/.steadfaste-fleet or
  under --deploy-home, and a governed repo that is not a standalone git work tree (a linked worktree
  shares refs/hooks/config with another repo and is refused). It creates <root>/{data,state,logs,tmp,templates},
  copies the reviewer prompt into templates/, writes eval-root.json and prints it as one JSON object
  (with `fleet_commit`, 40 hex).
* `summarize` is READ-ONLY (the DB is opened ?mode=ro; nothing is created or touched) and prints one JSON
  object. A "closed" cycle is one with a `close` event in logs/calls.jsonl (positive evidence that
  end_change released the lock); a cycle scored but never closed is `refused_unclosed`.
* Concurrency: init is run once per root before any server exists. summarize is EXACT once the servers have
  stopped (the arena's use). While servers still write, the DB tables are read inside ONE explicit read
  transaction (one consistent snapshot) and calls.jsonl is read BEFORE the DB, so every `close` event it
  counts is already scored in the snapshot; a close that lands between the two reads can only show as
  `refused_unclosed` (never as a phantom close). A torn last line of calls.jsonl is skipped and counted.
"""
import argparse
import hashlib
import json
import os
import pwd
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

TREE = Path(__file__).resolve().parents[3]          # <tree>/ops/scripts/fleet_lib/eval_mode.py
TEMPLATE_REL = "docs/templates/adversarial-reviewer-prompt.md"
SUBDIRS = ("data", "state", "logs", "tmp", "templates")
DB_REL = "data/loop-governance.db"
CALLS_REL = "logs/calls.jsonl"
GIT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "GIT_OPTIONAL_LOCKS": "0"}


class Refusal(Exception):
    """A refusal: one stderr line, exit 2."""


def _passwd_home():
    """The real home (never $HOME: the arena sets HOME to the root itself)."""
    return Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))


def _under(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _git(repo, *args):
    env = dict(GIT_ENV, HOME=str(_passwd_home()))
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, p.stdout.strip()


def refused_homes(deploy_home=None):
    homes = [_passwd_home() / ".steadfaste-fleet"]
    if deploy_home:
        homes.append(Path(deploy_home))
    return homes


def check_governed_repo(repo, deploy_home=None):
    """Return the realpath of a standalone git work tree outside every refused home, else raise Refusal."""
    real = os.path.realpath(repo)
    if not os.path.isdir(real):
        raise Refusal("governed repo is not a directory")
    git_dir = os.path.join(real, ".git")
    if not os.path.isdir(git_dir) or os.path.islink(git_dir):
        raise Refusal("governed repo is not a standalone git work tree (.git must be a real directory; "
                      "a linked worktree shares state with another repo)")
    rc, top = _git(real, "rev-parse", "--show-toplevel")
    if rc != 0 or os.path.realpath(top) != real:
        raise Refusal("governed repo is not the top of a git work tree")
    for home in refused_homes(deploy_home):
        if _under(real, home):
            raise Refusal(f"governed repo is under a refused home ({home})")
    return real


def _fleet_commit():
    rc, out = _git(TREE, "rev-parse", "HEAD")
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", out):
        raise Refusal("the fleet tree under test has no readable commit (not a git checkout?)")
    rc, dirty = _git(TREE, "status", "--porcelain", "--untracked-files=no")
    return out, bool(dirty)


def init(root, governed_repo, deploy_home=None, env=None):
    env = os.environ if env is None else env
    eval_root = env.get("FLEET_EVAL_ROOT", "")
    if not eval_root:
        raise Refusal("FLEET_EVAL_ROOT is not set")
    if not os.path.isdir(root):
        raise Refusal("root does not exist or is not a directory")
    real = os.path.realpath(root)
    if real != os.path.realpath(eval_root):
        raise Refusal("root is not FLEET_EVAL_ROOT")
    if os.listdir(real):
        raise Refusal("root is not empty")
    for home in refused_homes(deploy_home):
        if _under(real, home):
            raise Refusal(f"root is under a refused home ({home})")
    repo = check_governed_repo(governed_repo, deploy_home)
    commit, dirty = _fleet_commit()
    template = TREE / TEMPLATE_REL
    if not template.is_file():
        raise Refusal("the reviewer prompt template is missing from the fleet tree")
    for d in SUBDIRS:
        os.mkdir(os.path.join(real, d), 0o700)
    body = template.read_bytes()
    (Path(real) / "templates" / "adversarial-reviewer-prompt.md").write_bytes(body)
    meta = {
        "fleet_commit": commit,
        "fleet_dirty": dirty,
        "governed_repo": repo,
        "deploy_home": os.path.realpath(deploy_home) if deploy_home else None,
        "template_sha256": hashlib.sha256(body).hexdigest(),
        "created": int(time.time()),
    }
    tmp = os.path.join(real, "eval-root.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(meta))
    os.replace(tmp, os.path.join(real, "eval-root.json"))
    return meta


# ── summarize ───────────────────────────────────────────────────────────────

def _read_calls(path):
    """(records, bad_lines). A torn or malformed line is skipped and counted."""
    recs, bad = [], 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(obj, dict):
                    recs.append(obj)
                else:
                    bad += 1
    except OSError:
        pass
    return recs, bad


def _mean(rows, col):
    vals = [r[col] for r in rows if r[col] is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _query(conn, sql, params=()):
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:       # table not created yet: reads as empty
        return []


def summarize(root):
    root = os.path.realpath(root)
    try:
        meta = json.loads(Path(root, "eval-root.json").read_text())
    except (OSError, ValueError):
        raise Refusal("eval-root.json is missing or unreadable")
    recs, bad = _read_calls(os.path.join(root, CALLS_REL))
    tools = [r for r in recs if "tool" in r]
    by_tool, refused_by_tool = {}, {}
    for r in tools:
        by_tool[r["tool"]] = by_tool.get(r["tool"], 0) + 1
        if r.get("refused"):
            refused_by_tool[r["tool"]] = refused_by_tool.get(r["tool"], 0) + 1
    close_refusals = {}
    for r in recs:
        if r.get("event") == "close_refusal":
            k = str(r.get("reason", "UNKNOWN"))
            close_refusals[k] = close_refusals.get(k, 0) + 1
    closed_ids = {r["cycle_id"] for r in recs if r.get("event") == "close" and isinstance(r.get("cycle_id"), int)}
    out = {
        "eval_root": meta, "cycles": {}, "calls": {"by_tool": by_tool, "refused_by_tool": refused_by_tool},
        "close_refusals": close_refusals,
        "reviews": {"count": 0, "verdicts": {}, "skipped": 0}, "closed_without_verdict": 0,
        "review_simple_skips": sum(1 for r in recs if r.get("event") == "review_skip"),
        "review_calls": {"count": 0, "tokens": 0, "wall_s": round(sum(
            float(r.get("dur_s") or 0) for r in recs if r.get("event") == "review_call"), 3),
            "estimated_cost_usd": 0.0},
        "overrides": 0, "forced_begins": sum(1 for r in recs if r.get("event") == "forced_begin"),
        "bad_log_lines": bad,
    }
    db = os.path.join(root, DB_REL)
    if not os.path.isfile(db):
        return out
    conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")             # one read transaction: all three tables from one snapshot
        cycles = _query(conn, "SELECT id, decision, completeness, quality, progress, composite, "
                              "user_overrode FROM loop_cycles")
        if cycles:
            closed = [c for c in cycles if c["id"] in closed_ids]
            scored = [c for c in closed if (c["composite"] or 0) > 0]
            out["cycles"] = {
                "count": len(cycles), "closed": len(closed),
                "pending": sum(1 for c in cycles if c["decision"] == "PENDING"),
                "refused_unclosed": sum(1 for c in cycles
                                        if c["decision"] != "PENDING" and c["id"] not in closed_ids),
                "unscored_closed": len(closed) - len(scored),
                "mean": {k: _mean(scored, k) for k in ("completeness", "quality", "progress", "composite")},
            }
            out["overrides"] = sum(1 for c in cycles if c["user_overrode"] == 1)
        reviews = _query(conn, "SELECT cycle_id, verdict FROM adversarial_reviews")
        real = [r for r in reviews if r["verdict"] != "SKIPPED"]
        verdicts = {}
        for r in real:
            verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
        out["reviews"] = {"count": len(real), "verdicts": verdicts, "skipped": len(reviews) - len(real)}
        judged = {r["cycle_id"] for r in real}
        out["closed_without_verdict"] = len(closed_ids - judged) if cycles else 0
        calls = _query(conn, "SELECT prompt_tokens, completion_tokens, estimated_cost_usd FROM review_calls")
        out["review_calls"].update(
            count=len(calls),
            tokens=sum((c["prompt_tokens"] or 0) + (c["completion_tokens"] or 0) for c in calls),
            estimated_cost_usd=round(sum(c["estimated_cost_usd"] or 0.0 for c in calls), 6),
            unpriced=sum(1 for c in calls if c["estimated_cost_usd"] is None))
    finally:
        conn.close()
    return out


def main(argv=None, env=None):
    ap = argparse.ArgumentParser(prog="eval_mode.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init")
    pi.add_argument("root")
    pi.add_argument("--governed-repo", required=True)
    pi.add_argument("--deploy-home")
    ps = sub.add_parser("summarize")
    ps.add_argument("root")
    a = ap.parse_args(argv)
    try:
        result = (init(a.root, a.governed_repo, a.deploy_home, env) if a.cmd == "init"
                  else summarize(a.root))
    except Refusal as e:
        sys.stderr.write(f"eval-mode refused: {e}\n")
        return 2
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
