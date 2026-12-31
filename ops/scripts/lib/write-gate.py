#!/usr/bin/env python3
"""write-gate — the ONE interactive write gate, for any coding agent's pre-tool hook.

    echo '{"harness":"x","kind":"write","paths":["/repo/a"],"cwd":"/repo"}' | write-gate.py
    -> {"decision": "allow"|"deny", "reason": "<code>", "repo": <path|null>, "message": "..."}

A harness adapter translates its native payload into the normalized event below, runs this and
emits the harness's native block. It decides nothing itself.

EVENT   {"harness": str, "kind": "shell"|"write", "command": str (shell), "paths": [str] (write),
         "cwd": absolute str}
EXIT    0 = a verdict is on stdout. 2 = internal failure, a refusal on stderr. An adapter maps
        every non-zero exit, timeout and unparsable output to a BLOCK.

This file holds no classification table, reads no lock state and judges no receipt. It composes
three shared answers:
  loop-gov-classify.py (CLI or in-process)             is this command a write?
  loop-gov.py check_repo_lock '{"repo_path": ...}'     rc 0 covered, rc 1 refused, else unavailable
  lib/review-receipt-check.py --scan ...               does a CLEAN review receipt cover this range?

DECISION ORDER
  1. shell, classification unavailable       -> deny
  2. shell, mutates the governance store     -> deny, whatever else is true
  3. shell, read-only or sanctioned          -> allow, no lock
  4. shell, the begin_change bootstrap       -> allow (it is what creates coverage)
  5. shell, a lone `git push` of a range a    -> allow (closing a cycle releases the lock; the
     CLEAN review receipt covers                 receipt it wrote is the same accountability)
  6. anything else is write-class: every repo it is attributed to needs a live lock

ATTRIBUTION
  write  each path, symlinks resolved, to the repo above it. A path under no repo is allowed and
         never falls through to the cwd or to FLEET_SESSION_REPO. No usable path -> deny.
  shell  the repo containing cwd. Only when cwd is under no repo: FLEET_SESSION_REPO, if set.
         Neither -> allow. The command text is not searched for targets (that would be a second
         classifier), so a shell write into another repo is caught at commit time only.

BUDGET   classifier CLI 5 s; the receipt question and all lock checks together 15 s. An adapter
         that runs the classifier in-process leaves that computation to its own outer deadline.
ENV      FLEET_GOVERNANCE_CLI, FLEET_CLASSIFY_CLI, FLEET_GOVERNANCE_PYTHON, FLEET_RECEIPT_CLI,
         FLEET_GOVERNANCE_STATE_DIR, FLEET_SESSION_REPO.
Design: docs/design/agent-interop.md. Tests: tests/test_write_gate_core.py.
"""
from __future__ import annotations

import errno
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional

CLASSIFY_TIMEOUT = 5.0
LOCK_TIMEOUT = 15.0
MAX_NAMED_LOCKS = 3
MAX_DETAIL_LINES = 16


class ProcessPressure(Exception):
    """The host could not start a process required for a governance decision."""


class Tools:
    """Where the shared CLIs are. The parent of lib/ holds them both in the repo
    (ops/scripts) and when deployed (~/.steadfaste-fleet/scripts)."""

    def __init__(self, env: Mapping[str, str],
                 classify_timeout: float = CLASSIFY_TIMEOUT,
                 lock_timeout: float = LOCK_TIMEOUT,
                 in_process_classification: bool = False) -> None:
        self.python = env.get("FLEET_GOVERNANCE_PYTHON") or sys.executable or "python3"
        self.lock_cli = env.get("FLEET_GOVERNANCE_CLI") or _find_cli("loop-gov.py")
        self.classify_cli = env.get("FLEET_CLASSIFY_CLI") or _find_cli("loop-gov-classify.py")
        self.in_process_classification = in_process_classification and not env.get("FLEET_CLASSIFY_CLI")
        self.receipt_cli = env.get("FLEET_RECEIPT_CLI") or _find_receipt_cli()
        self.state_dir = env.get("FLEET_GOVERNANCE_STATE_DIR") or \
            str(Path.home() / ".steadfaste-fleet" / "state")
        self.classify_timeout = classify_timeout
        self.lock_timeout = lock_timeout


def _find_cli(name: str) -> str:
    beside = Path(__file__).resolve().parents[1] / name
    if beside.is_file():
        return str(beside)
    return str(Path.home() / ".steadfaste-fleet" / "scripts" / name)


def _find_receipt_cli() -> str:
    """The receipt rule is not deployed: like the pre-push hook and the Hermes enforcer, the
    deployed gate reads it from the fleet checkout."""
    beside = Path(__file__).resolve().parent / "review-receipt-check.py"
    if beside.is_file():
        return str(beside)
    return str(Path.home() / "steadfaste-fleet" / "ops" / "scripts" / "lib"
               / "review-receipt-check.py")


def _run(argv: list, timeout: float) -> tuple:
    """(rc, stdout, stderr); rc None when it could not run or ran out of time.

    The child gets its own process group and the whole group is killed on expiry: a grandchild
    holding the pipe open would otherwise keep us waiting past the timeout."""
    if timeout <= 0:
        return None, "", "timed out"
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.EAGAIN, errno.ENOMEM):
            program = Path(argv[1] if len(argv) > 1 and str(argv[1]).endswith(".py") else argv[0]).name
            raise ProcessPressure(
                f"GOVERNANCE RESOURCE EXHAUSTED — could not start {program} "
                f"({errno.errorcode[exc.errno]}, errno {exc.errno}). This call was refused.\n"
                "Retry when host load drops. If this persists, ask the operator to check "
                "process counts and memory on the shared host."
            ) from exc
        return None, "", f"{type(exc).__name__}: {exc}"
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        return None, "", f"timed out after {timeout:.0f}s"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


# ── the two shared answers ───────────────────────────────────────────────────

def classify(command: str, tools: Tools) -> tuple:
    """(verdict dict or None, detail). None = could not verify."""
    if tools.in_process_classification:
        try:
            spec = importlib.util.spec_from_file_location("fleet_write_classifier", tools.classify_cli)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {tools.classify_cli}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            verdict = module.classify_command(command)
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
        detail = json.dumps(verdict)
    else:
        rc, out, err = _run([tools.python, tools.classify_cli, command], tools.classify_timeout)
        detail = (out or err).strip()
        if rc != 0:
            return None, f"rc={rc} {(err or out).strip()}".strip()
        try:
            verdict = json.loads(out)
        except ValueError:
            return None, f"unparseable verdict: {detail}"
    if not (isinstance(verdict, dict) and isinstance(verdict.get("read_only"), bool)
            and isinstance(verdict.get("db_mutation"), bool)):
        return None, f"unexpected verdict: {detail}"
    return verdict, detail


def ask_lock(repo: str, tools: Tools, timeout: float) -> tuple:
    """("covered" | "refused" | "unavailable", detail)."""
    rc, out, err = _run([tools.python, tools.lock_cli, "check_repo_lock",
                         json.dumps({"repo_path": repo})], timeout)
    if rc == 0:
        return "covered", out.strip()
    if rc == 1:
        return "refused", (out or err).strip()
    return "unavailable", f"rc={rc} {(err or out).strip()}".strip()


# ── repo attribution ─────────────────────────────────────────────────────────

def repo_root(path: str) -> Optional[str]:
    """The nearest directory at or above `path` holding a `.git` entry (a file counts: worktrees
    and submodules). Symlinks are resolved first — a write lands where the link points. Only "not
    there" means absent; any other error propagates and becomes a refusal."""
    current = os.path.realpath(path)
    while True:
        try:
            os.lstat(os.path.join(current, ".git"))
            return current
        except (FileNotFoundError, NotADirectoryError):
            pass
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def write_repos(paths: Any, cwd: str) -> Optional[list]:
    """Distinct repos the paths are in; None when any path is unusable."""
    if not isinstance(paths, list) or not paths:
        return None
    repos: list = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            return None
        path = os.path.expanduser(raw)
        if not os.path.isabs(path):
            if not os.path.isabs(cwd):
                return None
            path = os.path.join(cwd, path)
        root = repo_root(path)
        if root and root not in repos:
            repos.append(root)
    return repos


def shell_repos(cwd: str, env: Mapping[str, str]) -> Optional[list]:
    """The cwd's repo, else the launcher's pin; None when there is no usable cwd."""
    if not os.path.isabs(cwd):
        return None
    root = repo_root(cwd)
    if root:
        return [root]
    pinned = (env.get("FLEET_SESSION_REPO") or "").strip()
    if not pinned:
        return []
    pinned = os.path.abspath(os.path.expanduser(pinned))
    # A pin that is not a repo is still asked about: the lock CLI refuses it.
    return [repo_root(pinned) or pinned]


# ── the bootstrap literal ────────────────────────────────────────────────────

# Same shape as isExplicitBeginChange in the Pi extension: the generic CLI, standalone, with a
# single-quoted JSON object. Narrower in one way: unquoted words may not hold `$`, a backtick,
# quotes, parentheses or a line break, so no substitution can ride along in --repo.
_WORD = r"[^\s;&|<>$`()'\"\\]+"
_BEGIN_CHANGE = re.compile(
    r"(?:python3?[ \t]+)?(" + _WORD + r")[ \t]+(?:--repo[ \t]+" + _WORD + r"[ \t]+)?"
    r"begin_change[ \t]+'(\{[^']*\})'")


def is_begin_change_bootstrap(command: str, cwd: str, lock_cli: str) -> bool:
    match = _BEGIN_CHANGE.fullmatch(command.strip())
    if not match:
        return False
    named = os.path.normpath(os.path.join(cwd, os.path.expanduser(match.group(1))))
    if named != os.path.abspath(os.path.expanduser(lock_cli)):
        return False
    try:
        payload = json.loads(match.group(2))
    except ValueError:
        return False
    repo = payload.get("repo_path") if isinstance(payload, dict) else None
    return isinstance(repo, str) and os.path.isabs(repo.strip())


# ── a push the closed cycle already reviewed ─────────────────────────────────

# Exactly one push and nothing else: no flag (so no --force, --no-verify, -C or -c), no URL, no
# compound. Narrower than the enforcer's recogniser; anything it cannot prove takes the lock path.
_REMOTE = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]*"
_LONE_PUSH = re.compile(r"git[ \t]+push(?:[ \t]+" + _REMOTE + r"(?:[ \t]+(" + _BRANCH + r"))?)?")


def _dogfood_pattern() -> "re.Pattern[str]":
    """The mandatory pre-push step, as ONE command: `bash <deployed fleet-dogfood.sh> [--force]`.
    Only the deployed script's exact path (absolute or `~`) is accepted: a looser path would let
    any file named fleet-dogfood.sh run lock-free. No other flag, no compound, no interpreter flag."""
    script = re.escape(str(Path.home() / ".steadfaste-fleet" / "scripts" / "fleet-dogfood.sh"))
    tilde = re.escape("~/.steadfaste-fleet/scripts/fleet-dogfood.sh")
    return re.compile(r"bash[ \t]+(?:" + script + "|" + tilde + r")(?:[ \t]+--force)?")


def _git(repo: str, timeout: float, *args: str) -> str:
    """stdout of a git command, or "" when it fails. "" is never a pass."""
    rc, out, _ = _run(["git", "-C", repo, *args], timeout)
    return out.strip() if rc == 0 else ""


def push_covered_by_receipt(command: str, repo: str, tools: Tools, deadline: float) -> bool:
    """True only when `command` is a lone push of HEAD and the shared receipt rule says a CLEAN
    receipt covers origin/main..HEAD. Every doubt, failure and timeout is False: the caller then
    asks for a lock exactly as before."""
    match = _LONE_PUSH.fullmatch(command.strip())
    dogfood = match is None and _dogfood_pattern().fullmatch(command.strip()) is not None
    if not match and not dogfood:
        return False

    def left() -> float:
        return deadline - time.monotonic()

    named = match.group(1) if match else None
    if named and named != "HEAD" and \
            named != _git(repo, left(), "symbolic-ref", "--quiet", "--short", "HEAD"):
        return False
    tip = _git(repo, left(), "rev-parse", "--verify", "--quiet", "HEAD")
    # The same range the pre-push hook and the enforcer ask about.
    base = _git(repo, left(), "merge-base", "origin/main", "HEAD")
    if not base:
        roots = _git(repo, left(), "rev-list", "--max-parents=0", "HEAD").splitlines()
        base = roots[-1].strip() if roots else ""
    if not tip or not base:
        return False
    # --scan-repo: the checker names the receipt after the repo's MAIN checkout, as the close and
    # the pre-push hook do, so a push from a linked worktree finds it (not after this folder).
    rc, out, _ = _run([tools.python, tools.receipt_cli, "--scan-repo", tools.state_dir,
                       tip, base, "--repo", repo], left())
    return rc == 0 and out.startswith("1 ")


# ── messages ─────────────────────────────────────────────────────────────────

def _bounded(detail: str) -> str:
    """Cut a long answer and say so: a silent cut reads as the whole answer."""
    if not detail:
        return "(no detail)"
    lines = detail.split("\n")
    if len(lines) <= MAX_DETAIL_LINES:
        return detail
    return "\n".join(lines[:MAX_DETAIL_LINES]) + \
        f"\n… {len(lines) - MAX_DETAIL_LINES} more line(s) omitted"


def _other_locks(detail: str) -> list:
    """Render the locks the predicate says do NOT cover this repo. Nothing is judged here; an
    unparsable answer yields no section."""
    try:
        parsed = json.loads(detail)
    except ValueError:
        return []
    others = parsed.get("other_locks") if isinstance(parsed, dict) else None
    others = [lk for lk in others if isinstance(lk, dict)] if isinstance(others, list) else []
    if not others:
        return []
    lines = ["Live locks on this host — none covers this repo:"]
    for lk in others[:MAX_NAMED_LOCKS]:
        repo = str(lk.get("repo_path") or "").strip() or "(records no repo_path — covers nothing)"
        lines.append(f"  - {repo}  (task: {lk.get('task_id') or 'unknown'}, "
                     f"agent: {lk.get('agent') or 'unknown'})")
    if len(others) > MAX_NAMED_LOCKS:
        lines.append(f"  … and {len(others) - MAX_NAMED_LOCKS} more")
    return lines + [""]


_OPERATOR_REMEDY = [
    "Operator remedy (in order, from the operator's own terminal):",
    "  1. python3 ~/steadfaste-fleet/ops/scripts/manage/fix-fleet-venv.py --check",
    "  2. bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
]


def refused_message(harness: str, repo: str, detail: str, tools: Tools) -> str:
    payload = json.dumps({"task_id": "...", "description": "...", "repo_path": repo},
                         ensure_ascii=False)
    return "\n".join([
        f"🛑 GOVERNANCE LOCK REQUIRED — this {harness} tool call writes, and no live lock "
        "covers this repo.",
        "",
        f"Repo: {repo}",
        "",
        *_other_locks(detail),
        "Open one (either reaches the SAME implementation), then retry:",
        "  the `loop-governance` MCP tool:  begin_change(task_id=\"...\", description=\"...\")",
        f"  the generic CLI:                 python3 {tools.lock_cli} begin_change '{payload}'",
        "",
        "The CLI form, alone on its line and with an absolute repo_path, is the only shell write",
        "exempt from this check. For work in a different repository, name that repo in repo_path.",
        "A plain `git push` (no flags) needs no lock once the cycle that reviewed those commits",
        "is closed: its CLEAN review receipt covers the push. A commit made after that close does",
        "not count. So does the lone pre-push step `bash ~/.steadfaste-fleet/scripts/fleet-dogfood.sh`",
        "(a quick delta deploy; the `--force` full redeploy is only for a deploy known to be stale),",
        "run by itself (no pipe, no `&&`): do NOT pipe a push or dogfood through tail.",
        "",
        "Read-only work needs no lock: read/search tools, or read-only commands (ls, cat, grep,",
        "git status, ...) and compounds of them. A redirect, a substitution, or any mutating",
        "command or flag is a write here.",
        "",
        "Governance said:",
        _bounded(detail),
    ])


def unavailable_message(harness: str, repo: str, detail: str, tools: Tools) -> str:
    return "\n".join([
        "🛑 GOVERNANCE UNAVAILABLE — refusing this write (fail CLOSED).",
        "",
        f"Repo: {repo}",
        f"Command: {tools.python} {tools.lock_cli} check_repo_lock ...",
        f"Result: {_bounded(detail)}",
        "",
        "The gate cannot verify that a lock covers this repo, so it must not allow the write.",
        f"Until governance can be reached, {harness} cannot write in a repo on this host. That is",
        "intended; there is no agent-side override.",
        "",
        *_OPERATOR_REMEDY,
        "  3. confirm: python3 ~/.steadfaste-fleet/scripts/loop-gov.py --list",
        f"  4. to remove the gate (operator decision): the fleet's {harness} installer, --remove",
    ])


def classify_unavailable_message(harness: str, command: str, detail: str, tools: Tools) -> str:
    classifier = (f"{tools.classify_cli} (in-process)" if tools.in_process_classification else
                  f"{tools.python} {tools.classify_cli} <command>")
    return "\n".join([
        "🛑 WRITE-CLASSIFICATION UNAVAILABLE — refusing this call (fail CLOSED).",
        "",
        f"Command: {_bounded(command)}",
        f"Tried: {classifier}",
        f"Result: {_bounded(detail)}",
        "",
        "The gate asks the ONE shared implementation what a command IS, and will not guess.",
        f"Until it can be reached, {harness} cannot run shell commands here, reads included.",
        "",
        *_OPERATOR_REMEDY,
        "  3. confirm: python3 ~/.steadfaste-fleet/scripts/loop-gov-classify.py 'ls'",
        f"  4. to remove the gate (operator decision): the fleet's {harness} installer, --remove",
    ])


def db_mutation_message(harness: str, command: str, detail: str) -> str:
    return "\n".join([
        "🛑 GOVERNANCE STORE IS APPEND-ONLY — refusing this write (fail CLOSED).",
        "",
        "The command mutates the loop-governance DB outside its sanctioned writers, so it is",
        f"refused OUTRIGHT rather than merely lock-gated. {harness} gets this verdict from the",
        "SAME contract the Hermes enforcer consults.",
        "",
        f"Command: {_bounded(command)}",
        "",
        "Use a sanctioned writer (adversarial-review.py / record-review.py) instead.",
        "",
        "The classification said:",
        _bounded(detail),
    ])


def unresolved_message(harness: str) -> str:
    return "\n".join([
        "🛑 GOVERNANCE CANNOT DETERMINE THE REPO — refusing this write (fail CLOSED).",
        "",
        f"The {harness} call named no usable target path (or no absolute working directory), so",
        "there is nothing to check a lock against. Retry with an absolute path; if the call did",
        f"name one, the {harness} write-gate adapter is reading the payload wrongly — report it.",
    ])


# ── the decision ─────────────────────────────────────────────────────────────

def _verdict(decision: str, reason: str, repo: Optional[str] = None, message: str = "") -> dict:
    return {"decision": decision, "reason": reason, "repo": repo, "message": message}


def decide(event: Any, env: Optional[Mapping[str, str]] = None,
           tools: Optional[Tools] = None, *, in_process_classification: bool = False) -> dict:
    """The verdict for one normalized event. Raises ValueError on a malformed event."""
    env = os.environ if env is None else env
    tools = tools or Tools(env, in_process_classification=in_process_classification)
    if not isinstance(event, dict):
        raise ValueError("the event must be a JSON object")
    harness = str(event.get("harness") or "agent")
    kind = event.get("kind")
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else ""

    if kind == "shell":
        command = event.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("a shell event needs a non-empty command")
        verdict, detail = classify(command, tools)
        if verdict is None:
            return _verdict("deny", "classify-unavailable", None,
                            classify_unavailable_message(harness, command, detail, tools))
        if verdict["db_mutation"]:
            return _verdict("deny", "db-mutation", None,
                            db_mutation_message(harness, command, detail))
        if verdict["read_only"]:
            return _verdict("allow", "read-only")
        if verdict.get("sanctioned") is not None:
            return _verdict("allow", "sanctioned")
        if is_begin_change_bootstrap(command, cwd, tools.lock_cli):
            return _verdict("allow", "begin-change-bootstrap")
        repos = shell_repos(cwd, env)
    elif kind == "write":
        repos = write_repos(event.get("paths"), cwd)
    else:
        raise ValueError(f"unknown event kind: {kind!r}")

    if repos is None:
        return _verdict("deny", "unresolved", None, unresolved_message(harness))
    if not repos:
        return _verdict("allow", "outside-any-repo")
    deadline = time.monotonic() + tools.lock_timeout
    for repo in repos:
        answer, detail = ask_lock(repo, tools, deadline - time.monotonic())
        if answer == "refused":
            # Asked only after governance answered "no lock": an unreachable governance stays
            # a refusal, and a held lock never pays for the receipt question.
            if kind == "shell" and push_covered_by_receipt(command, repo, tools, deadline):
                return _verdict("allow", "review-receipt", repo)
            return _verdict("deny", "lock-required", repo,
                            refused_message(harness, repo, detail, tools))
        if answer != "covered":
            return _verdict("deny", "governance-unavailable", repo,
                            unavailable_message(harness, repo, detail, tools))
    return _verdict("allow", "covered", repos[0])


def main() -> int:
    event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    sys.stdout.write(json.dumps(decide(event)) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProcessPressure as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001 — every internal failure is a refusal, never silence
        sys.stderr.write("GOVERNANCE UNAVAILABLE — refusing this call (fail CLOSED): the write "
                         f"gate failed internally ({type(exc).__name__}: {exc}). Ask the operator "
                         "to run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh\n")
        sys.exit(2)
