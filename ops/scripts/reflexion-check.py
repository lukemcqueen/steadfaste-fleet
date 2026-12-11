#!/usr/bin/env python3
"""reflexion-check — the reflexion gate's question, answered from HC's OWN
session/memory store (`mycortex_mem.tool_events`) instead of ~/.hermes/state.db.

WHY THIS EXISTS
---------------
The pre-commit reflexion gate asked `~/.hermes/state.db` whether this session had
loaded a skill. That file is HERMES-owned: a Pi / aider / Claude Code / CI session
has no Hermes and therefore no rows, so reflexion governance was structurally
unsatisfiable for every harness that is not Hermes — while a change to how Hermes
records tool calls could silently break the gate for everyone.

HC now records its own tool events in the session/memory store it already runs.
The gate asks THAT. No fallback: a fallback keeps the incumbent load-bearing and
hides a failure of HC's own recording instead of surfacing it.

SESSION IDENTITY
----------------
The session is the committer's ACTIVE GOVERNANCE LOCK (`session_id`), which is exactly
what the gate always used. The writer records under the same key — the enforcer
plugin has the Hermes session id, and it is the lock's session_id — so the
question and the answer cannot disagree about which session they mean.

EXIT CODES (a shell gate must be able to gate on this)
------------------------------------------------------
    0  the skill IS loaded in this session            → gate passes
    1  the skill is NOT loaded in this session        → gate refuses
    2  usage error
    3  HC's store could not be reached / is broken    → gate refuses, says why

Exit 3 is FAIL-CLOSED, matching the incumbent's NO-DB behaviour: a gate that
silently passes when it cannot verify is not a gate. The message says which
component is missing so the fix is obvious rather than mysterious.
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

GOV_DIR = Path.home() / ".steadfaste-fleet" / "state"
DEFAULT_SKILL = "verify-and-ship"

# The cron store this host runs its jobs from. Read ONLY to diagnose a refusal
# (never to answer the gate's question): see automated_session_job_hint.
DEFAULT_JOBS_FILE = Path.home() / ".hermes" / "cron" / "jobs.json"
# Hermes builds an automated session id as cron_<job_id>_<YYYYmmdd>_<HHMMSS> / bg_<...>.
AUTOMATED_SESSION_PREFIXES = ("cron_", "bg_")
# The Hermes toolset that carries skill_view/skills_list (hermes_cli/tools_config.py).
SKILLS_TOOLSET = "skills"

# Audited artefact-marker path (option 2): a tool-deprived automated session proves it
# did the reflexion check by committing a real answer file, not by loading a skill it
# cannot. The marker must carry the required header AND a minimum size, and it is keyed
# to the full session id, so an empty/stub or foreign file cannot satisfy the gate.
REFLEXION_MARKER_SUBDIR = Path("docs") / "evidence" / "briefings"
REFLEXION_MARKER_REQUIRED_HEADER = "## Reflexion Check"
REFLEXION_MARKER_MIN_BYTES = 200

EXIT_LOADED = 0
EXIT_NOT_LOADED = 1
EXIT_USAGE = 2
EXIT_STORE_UNREACHABLE = 3


def repo_slug() -> str:
    """The governed repo's slug — matches how the governance lock derives it."""
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return os.path.basename(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "generic"


def repo_root() -> "Path | None":
    """The governed repo's toplevel (git), or None when there is no checkout.

    The artefact-marker path only has meaning inside a checkout being committed —
    on a host with no git clone there is nothing to commit, so the marker path
    silently resolves to None and the gate stays fail-closed.
    """
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        out = r.stdout.strip()
        if r.returncode == 0 and out:
            return Path(out)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


# Session variables a harness exports, and the label loop-gov-mcp.py puts in the
# lock's session id (`sess_<label>_<value>`). tests/test_gate_session_lookup.py
# holds both of these to the server's own table and sanitiser.
SESSION_ENV = (
    ("FLEET_SESSION_KEY", "session_key"),
    ("PI_SESSION_ID", "pi_session_id"),
    ("CLAUDE_CODE_SESSION_ID", "claude_session"),
    ("CODEX_SESSION_ID", "codex_session"),
)


# The only shape the loop-gov server mints for a caller that named no session.
# Anything else (Hermes, cron_, bg_, another harness) is somebody's own lock.
SHARED_SESSION_ID = re.compile(r"sess_[0-9a-f]{12}")


def _sanitise(raw: str, limit: int = 80) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    return cleaned.strip("._-")[:limit]


def caller_session_ids() -> list[str]:
    """The ids THIS process's own lock could carry, most specific first."""
    ids = [os.environ.get("HERMES_SESSION_ID", "").strip()]
    for var, label in SESSION_ENV:
        value = _sanitise(os.environ.get(var, ""))
        ids.append(f"sess_{label}_{value}" if value else "")
    return [i for i in ids if i]


# `/clear` gives Claude's shell a new session id, but its MCP server keeps the one
# it started with and files the lock under it. Both are children of one Claude
# process, so the server records that process on the lock (`harness_pid`). A
# server started before that code records nothing; the id it was started with is
# still in its environment, and it is that same process's child.
CLAUDE_LABEL = "sess_claude_session_"


def _parent_pid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass  # no procfs (macOS)
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout
        return int(out.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def harness_pid() -> int:
    """The Claude process this command runs under, or 0. The variable alone is
    not believed: that process must be an ancestor of this one."""
    try:
        wanted = int(os.environ.get("CLAUDE_PID", ""))
    except ValueError:
        return 0
    pid = os.getpid()
    for _ in range(64):
        pid = _parent_pid(pid)
        if pid <= 1:
            return 0
        if pid == wanted:
            return wanted
    return 0


def _started_with(pid: int) -> str:
    """CLAUDE_CODE_SESSION_ID in that process's environment, or "". Nothing else
    of the environment is kept or shown."""
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0")
    except OSError:  # no procfs (macOS): `ps e` appends the environment
        try:
            entries = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)],
                                     capture_output=True, text=True, timeout=5).stdout.split()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    values = [e.partition("=")[2] for e in entries if e.startswith("CLAUDE_CODE_SESSION_ID=")]
    return _sanitise(values[-1]) if values else ""


# An interpreter RUNNING the server, not a command that only mentions its name.
GOV_SERVER = re.compile(r"\S+(\s+-[A-Za-z]+)*\s+(\S*/)?loop-gov-mcp\.py(\s|$)")


def _server_session_ids(harness: int) -> set[str]:
    """The session ids the governance servers of that Claude process file under."""
    try:
        table = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="],
                               capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    found = set()
    for line in table.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == str(harness) and GOV_SERVER.match(parts[2]):
            value = _started_with(int(parts[0]))
            if value:
                found.add(CLAUDE_LABEL + value)
    return found


def _from_my_harness(lock: dict, pid: int) -> bool:
    session = str(lock.get("session_id") or "")
    if not pid or not session.startswith(CLAUDE_LABEL):
        return False
    return lock.get("harness_pid") == pid or session in _server_session_ids(pid)


def evidence_session_id(session_id: str) -> str:
    """Where this context's skill loads are recorded. After `/clear` the lock
    keeps the old id, but the skills must be loaded again, under the new one."""
    current = _sanitise(os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    if current and session_id.startswith(CLAUDE_LABEL) \
            and session_id not in caller_session_ids():
        return CLAUDE_LABEL + current
    return session_id


def own_task_id() -> str:
    """The task of this caller's own lock, in any repo; "" if it holds none."""
    mine, pid = set(caller_session_ids()), harness_pid()
    for path in sorted(glob.glob(str(GOV_DIR / ".governance-*.json"))):
        try:
            with open(path) as fh:
                lock = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(lock, dict) and (lock.get("session_id") in mine
                                       or _from_my_harness(lock, pid)):
            return str(lock.get("task_id") or "")
    return ""


def _locks_for(slug: str, root: "Path | None") -> list[dict]:
    """This repo's locks: those on this very tree first, then newest heartbeat."""
    here = os.path.realpath(str(root)) if root else ""
    found = []
    for path in glob.glob(str(GOV_DIR / ".governance-*.json")):
        try:
            with open(path) as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            # A lock being written atomically can read partial — skip, never fail.
            continue
        if not isinstance(d, dict) or not d.get("session_id"):
            continue
        tree = str(d.get("repo_path") or "")
        d["_here"] = bool(here and tree) and os.path.realpath(tree) == here
        if d["_here"] or d.get("repo_slug") == slug:
            found.append(d)
    found.sort(key=lambda d: str(d.get("heartbeat_at") or ""), reverse=True)
    found.sort(key=lambda d: (not d["_here"],
                              str(d["session_id"]).startswith(AUTOMATED_SESSION_PREFIXES)))
    return found


def active_session_id(slug: str, require_own: bool = False) -> str:
    """The session the gates ask about. Another session's evidence never counts.

    1. The committer's own lock: by session id, else (after `/clear`) the lock
       its own Claude process holds.
    2. A caller that names its session may otherwise use only a shared (unnamed)
       lock on this very tree: a harness whose MCP server got no session id.
    3. Else, if other sessions hold locks here: refused when `require_own`,
       otherwise judged on the caller's OWN id (never skipped, never borrowed).
    A caller with no session id at all gets the best lock for this tree.
    Returns "" when there is no lock to speak of.
    """
    root = repo_root()
    # Asked about a repo other than the one we are in: this tree's path says nothing.
    locks = _locks_for(slug, root if root and root.name == slug else None)
    if not locks:
        return ""
    mine = caller_session_ids()
    if not mine:
        return locks[0]["session_id"]
    held = {d["session_id"] for d in locks}
    for sid in mine:
        if sid in held:
            return sid
    pid = harness_pid()
    for d in locks:
        if _from_my_harness(d, pid):
            return d["session_id"]
    for d in locks:
        if d["_here"] and SHARED_SESSION_ID.fullmatch(str(d["session_id"])):
            return d["session_id"]
    return "" if require_own else mine[0]


def _import_module(path: Path):
    """Import a module from an explicit path, or None (with the reason printed)."""
    try:
        spec = importlib.util.spec_from_file_location("hc_store_reflexion", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:  # noqa: BLE001 — reported, never faked
        print(f"reflexion-check: cannot load store module {path}: {exc}", file=sys.stderr)
        return None


def load_store_module():
    """Resolve HC's store module.

    Search order: `$repo/ops/services/mycortex-mem/store.py` (repo root derived from
    this file's location), then `~/.steadfaste-fleet/services/mycortex-mem/store.py`.
    Returns the module, or None when neither exists.
    """
    here = Path(__file__).resolve()
    for c in (here.parents[2] / "ops" / "services" / "mycortex-mem" / "store.py",
              Path.home() / ".steadfaste-fleet" / "services" / "mycortex-mem" / "store.py"):
        if c.is_file():
            return _import_module(c)
    return None


def skill_loaded(skill: str, session_id: str) -> tuple[int, str]:
    """(exit_code, message) for "did this session load this skill".

    Reads HC's own store only (mycortex_mem.tool_events, keyed by session_id). There
    is no fallback source and no run-time override of the store lookup.

    Returns (0, message) when loaded, (1, message) when not loaded, (3, message) when
    the store module is missing, unreachable, or raises. Never raises.
    """
    mod = load_store_module()
    if mod is None:
        return EXIT_STORE_UNREACHABLE, (
            "HC store module not found at ~/.steadfaste-fleet/services/mycortex-mem/store.py "
            "— run fleet-update.sh")
    try:
        store = mod.Store()
        if not store.available():
            return EXIT_STORE_UNREACHABLE, (
                "HC session/memory store unreachable — is mycortex-postgres running? "
                "(docker ps | grep mycortex-postgres)")
        if store.sessions.loaded_skill(skill, "", session_key=session_id):
            return EXIT_LOADED, f"LOADED {skill} (session {session_id})"
    except Exception as exc:  # noqa: BLE001 — a gate must answer, not crash
        return EXIT_STORE_UNREACHABLE, f"HC store error: {exc}"
    return EXIT_NOT_LOADED, f"NOT-LOADED {skill} (session {session_id})"


def _cron_job_id_from_session(session_id: str) -> str:
    """Job id embedded in an automated session id (`cron_<job_id>_<timestamp>`), else "".

    A background session uses the `bg_` prefix. An id whose first token after the prefix
    is empty yields "" so the caller says nothing rather than naming a job it guessed.
    """
    for prefix in AUTOMATED_SESSION_PREFIXES:
        if session_id.startswith(prefix):
            return session_id[len(prefix):].split("_", 1)[0].strip()
    return ""


def _job_allowlist_without_skills(job: dict) -> list[str] | None:
    """The job's explicit `enabled_toolsets` allowlist when it OMITS the skills toolset.

    `None`/absent means "no per-job allowlist": the job then follows
    `platform_toolsets.cron`, so this checker cannot claim a gap and claims nothing. An
    explicit allowlist that DOES carry the skills toolset is equally not a gap.
    """
    toolsets = job.get("enabled_toolsets")
    if not isinstance(toolsets, list) or not toolsets:
        return None
    if SKILLS_TOOLSET in toolsets:
        return None
    return [str(t) for t in toolsets]


def automated_session_job_hint(session_id: str, jobs_file: "Path | None" = None) -> list[str]:
    """Lines naming the FIX when an automated session's job cannot present skill_view.

    POSITIVE EVIDENCE ONLY: the session id is automated, its job id resolves in the cron
    store, and that job carries an explicit `enabled_toolsets` allowlist WITHOUT the skills
    toolset — so Hermes registers no skill tool in that session and the enforcer hook can
    never record a load: the gate's evidence is structurally impossible FOR THAT JOB, and
    telling the agent to "load the skill" is advice it cannot act on.

    Every other case returns [] — interactive session, unknown job, absent/unreadable
    store, no per-job allowlist: the gate never speculates about a cause it cannot see.
    This only DIAGNOSES; it never changes the answer or the exit code.
    """
    job_id = _cron_job_id_from_session(session_id)
    if not job_id:
        return []
    path = Path(jobs_file) if jobs_file is not None else DEFAULT_JOBS_FILE
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return []
    for job in jobs:
        if not isinstance(job, dict) or str(job.get("id") or "") != job_id:
            continue
        toolsets = _job_allowlist_without_skills(job)
        if toolsets is None:
            return []
        name = str(job.get("name") or job_id)
        return [
            f"  This session's cron job '{name}' ({job_id}) carries an explicit",
            f"  enabled_toolsets allowlist without '{SKILLS_TOOLSET}' ({', '.join(toolsets)}),",
            "  so no skill tool is registered and a load can never be recorded.",
            "  Fix the JOB, not the gate: give it the 'skills' toolset — set it for that job",
            "  via the cron API, or add 'skills' to platform_toolsets.cron in config.yaml",
            "  ('hermes cron edit' has no --enabled-toolsets flag).",
        ]
    return []


def automated_reflexion_marker(session_id: str) -> tuple[bool, str]:
    """(found, message) for an audited reflexion-answer marker FOR THIS session.

    Option 2 of the blocker doc: a session whose cron/bg job provably cannot
    register the skills toolset can never record a `skill_view` load, so the gate
    accepts a committed, non-trivial, session-keyed answer file under
    `<repo>/docs/evidence/briefings/` instead of the impossible tool_events row.

    Reachable ONLY with POSITIVE evidence that the session is automated AND its
    job carries an explicit `enabled_toolsets` allowlist without `skills`
    (`automated_session_job_hint` non-empty). Every other case — interactive
    session, unknown job, no allowlist, no git checkout, missing/stub marker —
    returns (False, "") so the gate stays fail-closed.
    """
    if not automated_session_job_hint(session_id):
        return False, ""
    root = repo_root()
    if root is None:
        return False, ""
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in session_id)
    for suffix in (".md", ".txt"):
        candidate = root / REFLEXION_MARKER_SUBDIR / f"Reflexion-check-{safe}{suffix}"
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text()
        except OSError:
            continue
        if (REFLEXION_MARKER_REQUIRED_HEADER in text
                and len(text) >= REFLEXION_MARKER_MIN_BYTES):
            return True, f"AUDITED-MARKER {candidate.relative_to(root)}"
    return False, ""


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="reflexion-check",
        description="Answer the reflexion gate's question from HC's own store.")
    ap.add_argument("--skill", default=DEFAULT_SKILL, help=f"skill name (default: {DEFAULT_SKILL})")
    ap.add_argument("--session", default="",
                    help="session id override (default: the committer's own governance lock)")
    ap.add_argument("--repo-slug", default="", help="repo slug override (default: git toplevel name)")
    ap.add_argument("--skip-no-session", action="store_true",
                    help="exit 0 (skip) when no active governance session — for non-HC repos "
                         "where an ungoverned/human commit has no session to judge")
    ap.add_argument("--own-task", action="store_true",
                    help="print the task of this caller's own governance lock, then exit")
    a = ap.parse_args()

    if a.own_task:
        print(own_task_id())
        return EXIT_LOADED

    if not a.skill.strip():
        print("reflexion-check: --skill must not be empty", file=sys.stderr)
        return EXIT_USAGE

    slug = a.repo_slug or repo_slug()
    session_id = a.session.strip() or active_session_id(slug, require_own=not a.skip_no_session)
    if not session_id:
        if a.skip_no_session:
            # An ungoverned commit (a human git commit, or a process with no
            # governance lock) has no session to judge, so there is nothing to
            # prove and nothing to skip past — pass through, don't block.
            print(f"NO-SESSION — reflexion gate skipped for repo '{slug}' "
                  "(no governed session; nothing to judge)")
            return EXIT_LOADED
        print(f"NO-SESSION — this session holds no governance lock for repo '{slug}'; "
              "call begin_change() before committing", file=sys.stderr)
        return EXIT_NOT_LOADED

    if not a.session.strip():
        session_id = evidence_session_id(session_id)

    code, message = skill_loaded(a.skill.strip(), session_id)
    if code == EXIT_NOT_LOADED:
        # Option 2: an automated session whose job provably cannot register a skill
        # tool may present a committed, session-keyed reflexion-answer marker instead.
        found, marker_msg = automated_reflexion_marker(session_id)
        if found:
            code = EXIT_LOADED
            message = marker_msg
    stream = sys.stdout if code == EXIT_LOADED else sys.stderr
    print(message, file=stream)
    if code == EXIT_NOT_LOADED:
        # Diagnosis only, and only where it can be POSITIVE: an automated session whose job
        # provably cannot register a skill tool (see automated_session_job_hint). The store-
        # unreachable branch is left exactly as it was — one line, rc 3, fail-closed.
        for line in automated_session_job_hint(session_id):
            print(line, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
