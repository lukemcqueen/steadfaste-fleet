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
import logging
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
    return out, (bool(dirty) if rc == 0 else None)     # None: state unknown, not "clean"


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
    except FileNotFoundError:               # no call has been logged yet: empty is true
        pass
    except OSError as e:                    # unreadable is NOT empty: refuse, never undercount
        raise Refusal("calls log unreadable: %s" % type(e).__name__)
    return recs, bad


def _mean(rows, col):
    vals = [r[col] for r in rows if r[col] is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _query(conn, sql, params=()):
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as e:      # parent of OperationalError: also "not a database", malformed image
        if isinstance(e, sqlite3.OperationalError) and "no such table" in str(e):
            return []                       # table not created yet: reads as empty
        raise Refusal("database unreadable: %s" % e)   # locked/corrupt is NOT empty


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
        "reviews": {"count": 0, "verdicts": {}, "skipped": 0, "cycle_level": 0, "blob_level": 0},
        "closed_without_verdict": 0,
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
        # A wide change (> CLOSE_SPLIT_OWN_LINES) is judged per BLOB, not per cycle: its verdicts live in
        # blob_reviews, which carries no cycle id. The DB is private to one cell, so every row there is
        # this cell's. They are counted as real reviews, split out so a reader can tell the two apart.
        blobs = _query(conn, "SELECT verdict FROM blob_reviews")
        blobs += _query(conn, "SELECT verdict FROM bulk_path_reviews")
        blob_verdicts = {}
        for b in blobs:
            blob_verdicts[b["verdict"]] = blob_verdicts.get(b["verdict"], 0) + 1
        for k, n in blob_verdicts.items():
            verdicts[k] = verdicts.get(k, 0) + n
        out["reviews"] = {"count": len(real) + len(blobs), "verdicts": verdicts,
                          "skipped": len(reviews) - len(real),
                          "cycle_level": len(real), "blob_level": len(blobs)}
        judged = {r["cycle_id"] for r in real}
        # With blob verdicts present a closed cycle without a cycle row was judged per blob, not unjudged
        # (the table has no cycle id, so this is exact only for one change per cell: design doc section 7).
        out["closed_without_verdict"] = (0 if blobs else len(closed_ids - judged)) if cycles else 0
        calls = _query(conn, "SELECT prompt_tokens, completion_tokens, estimated_cost_usd FROM review_calls")
        out["review_calls"].update(
            count=len(calls),
            tokens=sum((c["prompt_tokens"] or 0) + (c["completion_tokens"] or 0) for c in calls),
            estimated_cost_usd=round(sum(c["estimated_cost_usd"] or 0.0 for c in calls), 6),
            unpriced=sum(1 for c in calls if c["estimated_cost_usd"] is None))
    finally:
        conn.close()
    return out


# ── server bootstrap ────────────────────────────────────────────────────────
# Called by mcp-servers/loop-gov-mcp.py at import, ONLY when FLEET_EVAL_ROOT is set. Every check is a
# refusal (Refusal -> exit 3 + one "eval-start-refused: <reason>" stderr line, no ready marker).

FORBIDDEN_ENV = ("FLEET_DEPLOY_HOME", "FLEET_REPO", "FLEET_ENV_FILE", "GIT_DIR", "GIT_WORK_TREE",
                 "XDG_CONFIG_HOME")
KEY_ENV_NAMES = ("OPENROUTER_API_KEY",)
BACKENDS = ("llm", "off")


class ServerConfig(object):
    """What the server needs after a successful bootstrap. `key` is held here, never in os.environ."""

    def __init__(self, root, meta, backend, role, key):
        self.root = Path(root)
        self.meta = meta
        self.backend = backend
        self.role = role
        self.key = key
        self.governed_repo = meta["governed_repo"]
        self.data = self.root / "data"
        self.state = self.root / "state"
        self.logs = self.root / "logs"
        self.templates = self.root / "templates"
        self.refused_homes = refused_homes(meta.get("deploy_home"))

    def __repr__(self):                       # never leak the key through a repr/traceback
        return "ServerConfig(root=%r, backend=%r, role=%r)" % (str(self.root), self.backend, self.role)


def _read_key_fd(raw):
    try:
        fd = int(raw)
        if fd < 3:
            raise ValueError
        chunks = []
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
        os.close(fd)
        key = b"".join(chunks).decode("utf-8").strip()
    except (ValueError, OSError, UnicodeDecodeError):
        raise Refusal("invalid key fd")
    if not key:
        raise Refusal("invalid key fd")
    return key


def set_not_dumpable():
    """Linux: stop a same-uid ancestor reading this process's memory/environ through /proc."""
    if sys.platform.startswith("linux"):
        try:
            import ctypes
            ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)        # PR_SET_DUMPABLE = 4
        except Exception:
            pass


def server_bootstrap(environ, argv, tree=None):
    """Validate the whole start-up contract and return a ServerConfig (reads and closes the key fd)."""
    set_not_dumpable()
    tree = Path(tree).resolve() if tree else TREE
    root_raw = environ.get("FLEET_EVAL_ROOT", "")
    if not root_raw:
        raise Refusal("FLEET_EVAL_ROOT is not set")
    root = os.path.realpath(root_raw)
    home = environ.get("HOME", "")
    if not home or os.path.realpath(home) != root:
        raise Refusal("HOME is not FLEET_EVAL_ROOT")
    try:
        meta = json.loads(Path(root, "eval-root.json").read_text())
        repo = meta["governed_repo"]
    except (OSError, ValueError, KeyError, TypeError):
        raise Refusal("eval-root.json is missing or unreadable (run init first)")
    homes = refused_homes(meta.get("deploy_home"))
    extra = environ.get("FLEET_EVAL_REFUSE_DEPLOY_HOME")
    if extra:
        homes.append(Path(extra))
    for h in homes:
        if _under(root, h):
            raise Refusal("root is under a refused home (%s)" % h)
    for name in FORBIDDEN_ENV:
        if environ.get(name):
            raise Refusal("%s is set; eval mode takes nothing from the deploy or user environment" % name)
    backend = (environ.get("ADVERSARIAL_REVIEW_BACKEND") or "").strip().lower()
    if backend not in BACKENDS:
        raise Refusal("ADVERSARIAL_REVIEW_BACKEND must be llm or off in eval mode")
    here = Path(__file__).resolve()
    if not _under(here, tree / "ops" / "scripts" / "fleet_lib"):
        raise Refusal("fleet_lib is not from the tree under test")
    mod = sys.modules.get("fleet_lib")
    if mod is not None and getattr(mod, "__file__", None) and \
            not _under(mod.__file__, tree / "ops" / "scripts" / "fleet_lib"):
        raise Refusal("fleet_lib is not from the tree under test")
    sess = environ.get("FLEET_SESSION_REPO", "")
    if not sess or os.path.realpath(sess) != os.path.realpath(repo) or \
            not os.path.isdir(os.path.join(repo, ".git")):
        raise Refusal("FLEET_SESSION_REPO is not the governed repo recorded at init")
    for h in homes:
        if _under(repo, h):
            raise Refusal("governed repo is under a refused home (%s)" % h)
    tpl = Path(root, "templates", "adversarial-reviewer-prompt.md")
    try:
        if hashlib.sha256(tpl.read_bytes()).hexdigest() != meta.get("template_sha256"):
            raise Refusal("reviewer template differs from the one recorded at init")
    except OSError:
        raise Refusal("reviewer template is missing from the eval root")
    key_name = (environ.get("ADVERSARIAL_REVIEW_API_KEY_ENV") or "").strip()
    fd_raw = environ.get("FLEET_EVAL_KEY_FD")
    key = ""
    if backend == "off":
        if fd_raw is not None:
            raise Refusal("a key fd was passed with the off backend")
    else:
        for n in ("ADVERSARIAL_REVIEWER_MODEL", "ADVERSARIAL_REVIEW_LIGHT_MODEL"):
            if not (environ.get(n) or "").strip():
                raise Refusal("%s is required with the llm backend (no model routing in eval mode)" % n)
        for n in KEY_ENV_NAMES + ((key_name,) if key_name else ()):
            if environ.get(n):
                raise Refusal("a reviewer key is already in the environment (%s); it must arrive on the fd" % n)
        if fd_raw is None:
            raise Refusal("invalid key fd")
        key = _read_key_fd(fd_raw)
    role = ""
    if "--role" in argv:
        i = argv.index("--role")
        role = argv[i + 1] if i + 1 < len(argv) else ""
    return ServerConfig(root, meta, backend, role, key)


class Redactor(object):
    """logging.Filter: replace the key (and its Bearer form) in every record."""

    def __init__(self, key):
        self.key = key

    def filter(self, record):
        if self.key:
            try:
                msg = record.getMessage()
            except Exception:
                msg = str(record.msg)
            if self.key in msg or self.key in str(record.args):
                record.msg, record.args = msg.replace(self.key, "[redacted]"), ()
            if record.exc_info and not record.exc_text:
                try:
                    record.exc_text = logging.Formatter().formatException(record.exc_info)
                except Exception:
                    record.exc_text = "[unformattable exception]"
            if record.exc_text:
                record.exc_text = record.exc_text.replace(self.key, "[redacted]")
            if getattr(record, "stack_info", None):
                record.stack_info = record.stack_info.replace(self.key, "[redacted]")
        return True


def redact(text, key):
    return text.replace(key, "[redacted]") if key and isinstance(text, str) else text


def ready_path(root, role):
    return Path(root) / ("ready-%s.json" % role)


def clear_ready(root, role):
    try:
        os.unlink(str(ready_path(root, role)))
    except OSError:
        pass


def write_ready(root, role):
    tmp = Path(root) / (".ready-%s.%d.tmp" % (role, os.getpid()))
    tmp.write_text(json.dumps({"role": role, "pid": os.getpid(), "nonce": os.urandom(8).hex()}))
    os.replace(str(tmp), str(ready_path(root, role)))


def append_call(root, obj):
    """Append one telemetry record to logs/calls.jsonl. Never raises (telemetry must not
    break a call); one O_APPEND write per line so concurrent writers cannot interleave."""
    try:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(Path(root) / CALLS_REL), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        pass


def append_log_line(root, line):
    with open(str(Path(root) / "logs" / "loop-governance.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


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
