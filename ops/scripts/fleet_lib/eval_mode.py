#!/usr/bin/env python3
"""Fleet eval mode: the arena's whole contract with the fleet (docs/design/eval-mode.md).

Run ONLY as a script, by absolute path, in isolated mode, from an empty cwd:

    <fleet venv python> -I <fleet>/ops/scripts/fleet_lib/eval_mode.py \
        init <root> --governed-repo <ws> [--deploy-home <dir>]
    <fleet venv python> -I <fleet>/ops/scripts/fleet_lib/eval_mode.py summarize <root>

with FLEET_EVAL_ROOT=<root> in an allowlisted environment (no PYTHON*). The
module finds fleet_lib from its own __file__ (never from the cwd or PYTHONPATH),
so a module the contestant planted cannot fabricate the telemetry.

Output is one JSON object on stdout. A refusal is one `eval-start-refused:` line
on stderr and exit code 3, the same contract as the MCP server's start.

This file must PARSE on old interpreters so the version gate below can report
the problem instead of a SyntaxError: keep it to Python 3.8 syntax.
"""
import sys


def _refuse(reason):
    sys.stderr.write("eval-start-refused: " + reason + "\n")
    sys.stderr.flush()
    sys.exit(3)


if sys.version_info < (3, 11):
    _refuse("Python 3.11 or later is required (this is %d.%d)" % tuple(sys.version_info[:2]))

import json  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

# The same bootstrap as the MCP servers in eval mode: ONLY this code tree's
# ops/scripts, never the deployed script dirs.
_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from fleet_lib.paths import EvalRootRefused, code_tree, eval_root  # noqa: E402

SUBDIRS = ("data", "state", "logs", "tmp")
DEFAULT_CONFIG = {  # identical to loop-gov-mcp.py's _config() default
    "version": 1,
    "weights": {"completeness": 0.4, "quality": 0.3, "progress": 0.3},
    "thresholds": {"stop": 8.0, "loop": 5.0, "move_on": 3.0},
    "embed_weight": 0.15,
    "no_progress_limit": 3,
}


def only_client_hangup(err):
    """True when a server's exit error is nothing but the client closing its stdio
    pipes (an agent such as codex exits without waiting for the last flush): a
    disconnect, not a server fault. Anything else in the group keeps it an error."""
    if isinstance(err, (BrokenPipeError, ConnectionResetError)):
        return True
    if isinstance(err, BaseExceptionGroup):
        return all(only_client_hangup(e) for e in err.exceptions)
    return False


def _git(*args):
    env = {"PATH": "/usr/bin:/bin", "GIT_OPTIONAL_LOCKS": "0", "LANG": "C.UTF-8"}
    try:
        p = subprocess.run(["git", "-C", str(code_tree())] + list(args), env=env,
                           capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001
        return None
    return p.stdout if p.returncode == 0 else None


def fleet_commit():
    """The fleet commit this code tree is at: a 40-hex SHA, or None. Every eval
    measurement is attributed to it, so callers REFUSE rather than record a blank."""
    head = (_git("rev-parse", "--verify", "HEAD") or "").strip()
    if len(head) == 40 and all(c in "0123456789abcdef" for c in head):
        return head
    return None


def init_eval_root(path, governed_repo, deploy_home=None):
    """Run every eval_root() refusal check on `path`, THEN create the layout."""
    os.environ["FLEET_EVAL_ROOT"] = str(path)
    os.environ["FLEET_SESSION_REPO"] = str(governed_repo)                 # step 3f
    if deploy_home:
        os.environ["FLEET_EVAL_REFUSE_DEPLOY_HOME"] = str(deploy_home)    # step 3d
    try:
        root = eval_root()
    except EvalRootRefused as e:
        _refuse(str(e))
    if root is None:
        _refuse("FLEET_EVAL_ROOT is not set")
    if (root / "eval-root.json").exists():
        _refuse("eval root %s is already initialised" % root)
    if any(root.iterdir()):
        _refuse("eval root %s is not empty" % root)
    head = fleet_commit()
    if head is None:
        _refuse("the fleet code tree %s has no resolvable git HEAD: an eval run must "
                "record the fleet commit it measures" % code_tree())
    for d in SUBDIRS:
        (root / d).mkdir()
    (root / "data" / "loop-governance-config.json").write_text(json.dumps(DEFAULT_CONFIG, indent=2))
    status = _git("status", "--porcelain", "--untracked-files=no")
    meta = {"fleet_commit": head, "dirty": None if status is None else bool(status.strip()),
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = root / "eval-root.json.tmp"
    tmp.write_text(json.dumps(meta))
    os.replace(tmp, root / "eval-root.json")
    return dict(meta, root=str(root))


def _snapshot_db(db, into):
    """Copy the DB with its -wal/-shm into a private dir and open the COPY: even a
    mode=ro open of a WAL database writes its -shm/-wal, and summarize must not
    write to the eval root at all."""
    import shutil
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db) + suffix)
        if src.is_file():
            shutil.copy2(src, Path(into) / (db.name + suffix))
    return sqlite3.connect(str(Path(into) / db.name))


def _table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def _decision_key(d):
    """Normalise both decision spellings the store has used ("MOVE_ON", "MOVE ON → ...")."""
    d = (d or "").strip()
    for k in ("PENDING", "STOP", "LOOP", "MOVE"):
        if d.upper().startswith(k):
            if k == "STOP":
                return "STOP_FAIL" if "✗" in d else "STOP"
            return "MOVE_ON" if k == "MOVE" else k
    return d or "UNKNOWN"


def summarize(path):
    """Read-only telemetry for one eval root (design: Telemetry)."""
    root = Path(path)
    out = {"root": str(root), "eval_root": None, "cycles": {}, "calls": {}, "close_refusals": {},
           "reviews": {}, "review_calls": {}, "task_events": {}, "servers": {}}
    meta = root / "eval-root.json"
    if meta.is_file():
        out["eval_root"] = json.loads(meta.read_text())
    for marker in sorted(root.glob("ready-*.json")):
        out["servers"][marker.stem[len("ready-"):]] = json.loads(marker.read_text())

    db = root / "data" / "loop-governance.db"
    if db.is_file():
        import tempfile
        snap = tempfile.TemporaryDirectory(prefix="eval-summarize-")
        con = _snapshot_db(db, snap.name)
        try:
            if _table(con, "loop_cycles"):
                rows = con.execute("SELECT decision, completeness, quality, progress, composite, "
                                   "unscored_reason FROM loop_cycles").fetchall()
                dec = {}
                for r in rows:
                    k = _decision_key(r[0])
                    dec[k] = dec.get(k, 0) + 1
                scored = [r for r in rows if _decision_key(r[0]) != "PENDING"]
                out["cycles"] = {
                    "count": len(rows), "pending": dec.get("PENDING", 0),
                    "closed": len(rows) - dec.get("PENDING", 0), "decisions": dec,
                    "unscored": sum(1 for r in rows if r[5]),
                    "mean": {"completeness": _mean([r[1] for r in scored]),
                             "quality": _mean([r[2] for r in scored]),
                             "progress": _mean([r[3] for r in scored]),
                             "composite": _mean([r[4] for r in scored])},
                }
            # Two stores: a cycle-level verdict (adversarial_reviews, incl. eval `off`'s
            # SKIPPED) and per-blob verdicts (blob_reviews: a wide change is judged blob
            # by blob, with no cycle-level row unless a blob blocks). Both are reviews.
            cyc = con.execute("SELECT verdict, reviewer_model FROM adversarial_reviews").fetchall() \
                if _table(con, "adversarial_reviews") else []
            blob = con.execute("SELECT verdict, reviewer_model FROM blob_reviews").fetchall() \
                if _table(con, "blob_reviews") else []
            if cyc or blob:
                verdicts, models = {}, {}
                for v, m in cyc + blob:
                    verdicts[v] = verdicts.get(v, 0) + 1
                    models[m] = models.get(m, 0) + 1
                out["reviews"] = {"count": len(cyc) + len(blob), "cycle_level": len(cyc),
                                  "per_blob": len(blob), "verdicts": verdicts, "models": models}
            if _table(con, "review_calls"):
                rc = con.execute("SELECT COUNT(*), SUM(prompt_tokens), SUM(completion_tokens), "
                                 "SUM(reasoning_tokens), SUM(estimated_cost_usd) "
                                 "FROM review_calls").fetchone()
                out["review_calls"] = {"count": rc[0], "prompt_tokens": rc[1] or 0,
                                       "completion_tokens": rc[2] or 0,
                                       "reasoning_tokens": rc[3] or 0,
                                       "estimated_cost_usd": rc[4] or 0.0}
            if _table(con, "task_events"):
                ev = {}
                for t, n in con.execute("SELECT event_type, COUNT(*) FROM task_events GROUP BY 1"):
                    ev[t] = n
                tr = [{"from": a, "to": b} for a, b in con.execute(
                    "SELECT from_state, to_state FROM task_events "
                    "WHERE event_type='state_transition' ORDER BY id")]
                out["task_events"] = {"by_type": ev, "transitions": tr}
        finally:
            con.close()
            snap.cleanup()

    calls = root / "logs" / "eval-calls.jsonl"
    if calls.is_file():
        by_tool, refused, heads = {}, {}, []
        ac = scope = malformed = 0
        for line in calls.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            # A server killed mid-write leaves a truncated last line: COUNT what cannot
            # be read, so under-reported totals are visible instead of silent.
            try:
                c = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(c, dict):
                malformed += 1
                continue
            t = str(c.get("tool", ""))
            by_tool[t] = by_tool.get(t, 0) + 1
            if c.get("refused"):
                refused[t] = refused.get(t, 0) + 1
                heads.append({"tool": t, "head": c.get("head", "")})
            if t == "begin_change" and not c.get("refused"):
                n = c.get("acceptance_criteria") or 0
                ac += n if isinstance(n, int) and not isinstance(n, bool) else 0
                scope += 1 if c.get("allowed_scope") else 0
        out["calls"] = {"by_tool": by_tool, "refused_by_tool": refused, "refusals": heads,
                        "acceptance_criteria_declared": ac, "allowed_scope_declared": scope,
                        "malformed_lines": malformed}

    log = root / "logs" / "loop-governance.log"
    if log.is_file():
        import re
        pat = re.compile(r"close refused for cycle \S+ \(([A-Z_]+)\)")
        for m in pat.finditer(log.read_text(encoding="utf-8", errors="replace")):
            out["close_refusals"][m.group(1)] = out["close_refusals"].get(m.group(1), 0) + 1
    return out


def main(argv):
    if len(argv) < 2 or argv[0] not in ("init", "summarize"):
        _refuse("usage: eval_mode.py init <root> --governed-repo <ws> [--deploy-home <dir>] "
                "| summarize <root>")
    cmd, root = argv[0], argv[1]
    env_root = os.environ.get("FLEET_EVAL_ROOT")
    if not env_root or env_root != root:
        _refuse("FLEET_EVAL_ROOT must equal the root given on the command line")
    if cmd == "summarize":
        if len(argv) != 2:
            _refuse("summarize takes exactly one root")
        print(json.dumps(summarize(root)))
        return 0
    rest = argv[2:]
    opts = {}
    while rest:
        flag = rest.pop(0)
        if flag not in ("--governed-repo", "--deploy-home") or not rest or flag in opts:
            _refuse("bad init argument %r" % flag)
        opts[flag] = rest.pop(0)
    if "--governed-repo" not in opts:
        _refuse("init needs --governed-repo <workspace>")
    print(json.dumps(init_eval_root(root, opts["--governed-repo"], opts.get("--deploy-home"))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
