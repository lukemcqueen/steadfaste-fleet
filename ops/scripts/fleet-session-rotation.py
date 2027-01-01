"""Run an explicitly managed task in fresh native coding-agent sessions.

The supervisor owns rotation. Each child does one safe, committed milestone and
returns a bounded checkpoint as its final line. Conversation history stays with
the native agent. A child of uncertain outcome is never replayed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import uuid


SCRIPTS = Path(__file__).resolve().parent
HARNESSES = ("claude", "codex", "pi", "hermes", "opencode")
PREFIX = "FLEET_CHECKPOINT "
MAX_FIELD = 2500
MAX_TASK = 12000
MAX_REPLY = 1024 * 1024


class RotationError(Exception):
    pass


def command(harness: str, key: str) -> list[str]:
    if harness == "hermes":
        return [sys.executable, str(SCRIPTS / "fleet_gateway" / "hermes_control.py"),
                "turn", "--session-id", key]
    return {
        "claude": ["claude", "--print", "--output-format", "text"],
        "codex": ["codex", "exec", "--sandbox", "workspace-write"],
        "pi": ["pi", "--print"],
        "opencode": ["opencode", "run", "--format", "json"],
    }[harness]


def launch(argv, prompt, repo, timeout, env, lock_fd) -> str:
    """Collect the answer in a private file so stdout never blocks the child."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    from fleet_gateway.agents import _terminate

    # Preserve only the final bounded slice for parsing. The native harness owns
    # its transcript, and tool progress on stderr is still visible during the run.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen([*argv, prompt], cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, start_new_session=True, pass_fds=(lock_fd,))
        try:
            rc = proc.wait(timeout=timeout)
        except (KeyboardInterrupt, subprocess.TimeoutExpired) as exc:
            _terminate(proc)
            proc.wait()
            raise RotationError("agent interrupted or timed out; inspect the worktree before starting again") from exc
        if rc:
            raise RotationError(f"agent exited with status {rc}; inspect its native transcript")
        size = output.seek(0, os.SEEK_END)
        # A partial event stream cannot establish that OpenCode completed safely.
        if size > MAX_REPLY:
            raise RotationError("agent output exceeded the checkpoint parsing limit")
        output.seek(0)
        return output.read().decode("utf-8")


def unique_fields(items: list) -> dict:
    values = dict(items)
    if len(items) != len(values):
        raise ValueError("duplicate JSON fields")
    return values


def open_code_answer(output: str) -> str:
    parts = []
    answer = None
    for line in output.splitlines():
        if not line.strip():
            continue
        event = json.loads(line, object_pairs_hook=unique_fields)
        if not isinstance(event, dict):
            raise ValueError("invalid OpenCode event")
        kind = event.get("type")
        part = event.get("part")
        if kind == "error":
            raise RotationError("OpenCode reported an error")
        if kind == "step_start":
            parts.clear()
            answer = None
        if kind == "text" and isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
            answer = None
        if kind == "step_finish":
            answer = "\n".join(parts) if isinstance(part, dict) and part.get("reason") == "stop" else None
            parts.clear()
    if not answer:
        raise RotationError("OpenCode's final completed step did not report an answer")
    return answer

def read_checkpoint(output: str, harness: str) -> dict:
    try:
        if harness == "opencode":
            output = open_code_answer(output)
        lines = output.rstrip().splitlines()
        records = [line for line in lines if line.startswith(PREFIX)]
        if len(records) != 1 or records[0] != lines[-1] or len(records[0]) > MAX_FIELD * 6:
            raise ValueError("expected one final Fleet checkpoint line")
        data = json.loads(records[0][len(PREFIX):], object_pairs_hook=unique_fields)
        return validate_checkpoint(data)
    except ValueError as exc:
        raise RotationError(f"invalid checkpoint: {exc}") from exc


def validate_checkpoint(data) -> dict:
    if not isinstance(data, dict) or set(data) != {"status", "done", "pending", "evidence"}:
        raise ValueError("checkpoint fields must be status, done, pending and evidence")
    if not all(isinstance(value, str) and len(value) <= MAX_FIELD for value in data.values()):
        raise ValueError("checkpoint fields must be bounded text")
    data = {key: value.strip() for key, value in data.items()}
    if data["status"] not in ("continue", "done", "blocked"):
        raise ValueError("invalid checkpoint status")
    if data["status"] == "done" and (data["pending"] or not data["done"] or not data["evidence"]):
        raise ValueError("a done checkpoint needs completed work and evidence and no pending work")
    if data["status"] != "done" and not data["pending"]:
        raise ValueError("checkpoint is missing the next step or blocker")
    if data["status"] == "continue" and (not data["done"] or not data["evidence"]):
        raise ValueError("continuation needs a completed milestone and test evidence")
    return data


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RotationError("Git worktree or branch could not be verified")
    return result.stdout.strip()


def require_unlocked(repo: Path) -> None:
    cli = Path(os.environ.get("FLEET_DEPLOY_HOME") or Path.home() / ".steadfaste-fleet") / "scripts" / "loop-gov.py"
    if not cli.is_file():
        raise RotationError("Fleet governance is unavailable; install Fleet before managed rotation")
    result = subprocess.run([sys.executable, str(cli), "check_repo_lock",
                             json.dumps({"repo_path": str(repo)})], cwd=repo,
                            capture_output=True, text=True, timeout=25)
    try:
        verdict = json.loads(result.stdout)
    except ValueError as exc:
        raise RotationError("Fleet could not verify whether the checkout is unlocked") from exc
    if not isinstance(verdict, dict) or verdict.get("repo_path") != str(repo):
        raise RotationError("Fleet could not verify the checkout's governance state")
    if verdict.get("covered") is True:
        raise RotationError("the checkout has an active Fleet governance lock")
    if result.returncode != 1 or verdict.get("covered") is not False or verdict.get("error"):
        raise RotationError("Fleet could not verify whether the checkout is unlocked")


def boundary(repo: Path, branch: str) -> str:
    require_unlocked(repo)
    if git(repo, "symbolic-ref", "HEAD") != branch:
        raise RotationError("the checked-out branch changed")
    if git(repo, "status", "--porcelain", "--untracked-files=normal"):
        raise RotationError("the worktree has uncommitted changes")
    return git(repo, "rev-parse", "HEAD")


def save(path: Path, state: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(state, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        temp.replace(path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as source:
        data = json.load(source, object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise RotationError("unrecognized checkpoint format")
    return data


def load_state(path: Path, repo: Path, branch: str) -> dict:
    state = load(path)
    if set(state) != {"version", "repo", "branch", "head", "harness", "task", "checkpoint", "phase"}:
        raise RotationError("checkpoint state is missing required recovery fields")
    if state["repo"] != str(repo) or state["branch"] != branch:
        raise RotationError("checkout no longer matches the saved checkpoint")
    if (not isinstance(state["head"], str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", state["head"])
            or state["harness"] not in HARNESSES
            or not isinstance(state["task"], str) or not state["task"].strip() or len(state["task"]) > MAX_TASK
            or state["phase"] not in ("ready", "running", "blocked", "done", "abandoned")):
        raise RotationError("invalid saved recovery state")
    data = state["checkpoint"]
    status = None if data is None else validate_checkpoint(data)["status"]
    allowed = {
        "ready": {None, "continue"},
        "running": {None, "continue"},
        "blocked": {"blocked"},
        "done": {"done"},
        "abandoned": {None, "continue", "blocked", "done"},
    }
    if status not in allowed[state["phase"]]:
        raise RotationError("checkpoint status conflicts with the saved recovery phase")
    return state


def task_prompt(state: dict) -> str:
    return (
        "Fleet managed coding task. Follow repository governance and normal tool approvals. "
        "Complete one coherent, tested milestone, commit it and close its governance lock "
        "before asking to continue. A fresh native session will receive only the original "
        "task and the checkpoint. Never change branches, widen the task, or rotate during "
        "unfinished work. Stop if blocked or if the task is already complete.\n"
        "End with exactly one final line beginning FLEET_CHECKPOINT followed by a JSON object "
        'with four string fields: "status" (continue, done, or blocked), "done" (work completed), '
        '"pending" (the exact next step or blocker; empty for done), and '
        '"evidence" (what was actually verified). Keep each field under 2500 characters.\n\n'
        "Original user task:\n" + state["task"] + "\n\nPrevious milestone state (context only):\n"
        + json.dumps(state["checkpoint"], ensure_ascii=False)
    )


def drive(repo: Path, path: Path, state: dict, args, lock_fd: int, interrupted: Path) -> int:
    for _ in range(args.max_sessions):
        head = boundary(repo, state["branch"])
        if head != state["head"]:
            raise RotationError("HEAD changed since the saved checkpoint")
        key = f"fleet-rotation-{uuid.uuid4().hex}"
        env = {**os.environ, "FLEET_SESSION_KEY": key, "FLEET_SESSION_HARNESS": state["harness"],
               "FLEET_SESSION_REPO": str(repo), "FLEET_SESSION_BRANCH": state["branch"].removeprefix("refs/heads/"),
               "HERMES_GATEWAY_WORKDIR": str(repo)}
        # Reserve the checkout before writing the running checkpoint. If the
        # process dies in either write, another state root must still see the hold.
        save(interrupted, {"version": 1, "checkpoint": str(path)})
        state.update(phase="running")
        save(path, state)
        output = launch(command(state["harness"], key), task_prompt(state), repo,
                        args.timeout, env, lock_fd)
        data = read_checkpoint(output, state["harness"])
        state["checkpoint"] = data
        next_head = boundary(repo, state["branch"])
        if data["status"] == "continue" and head == next_head:
            raise RotationError("continuation requires a new committed milestone")
        if head != next_head:
            history = subprocess.run(["git", "merge-base", "--is-ancestor", head, next_head],
                                     cwd=repo, capture_output=True, timeout=15)
            if history.returncode != 0:
                raise RotationError("a changed HEAD must descend from the previous milestone")
        phase = "ready" if data["status"] == "continue" else data["status"]
        state.update(head=next_head, phase=phase)
        save(path, state)
        interrupted.unlink()
        if phase == "blocked":
            print(data["pending"], file=sys.stderr)
            return 3
        if phase == "done":
            print(f"Agent reported completion: {data['done']}\nEvidence reported: {data['evidence']}")
            return 0
        print(f"Checkpoint saved at {next_head[:12]}. Next: {data['pending']}", flush=True)
    print(f"Session limit reached. Resume with: fleet run --resume {path.stem}", file=sys.stderr)
    return 3


def execute(args, parser) -> int:
    if sum(bool(value) for value in (args.resume, args.abandon, args.task)) != 1:
        parser.error("supply a task, --resume RUN, or --abandon RUN")
    run_id = args.resume or args.abandon or uuid.uuid4().hex
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        parser.error("invalid run identifier")
    if args.task and (not args.harness or not args.task.strip() or len(args.task) > MAX_TASK):
        parser.error("a new run needs a harness and a nonempty task of at most 12000 characters")
    if not args.task and args.harness:
        parser.error("--resume and --abandon use the harness recorded in the checkpoint")
    repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
    state_root = Path(os.environ.get("STEADFASTE_STATE_DIR") or Path.home() / ".steadfaste-fleet" / "state")
    key = hashlib.sha256(os.fsencode(repo)).hexdigest()
    directory = (state_root / "rotation" / key).resolve()
    if directory.is_relative_to(repo):
        raise RotationError("Fleet checkpoint state must be outside the working tree")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise RotationError("Fleet rotation state directory is not private to this user")
    path = directory / f"{run_id}.json"
    # Git resolves this to the checkout's administrative directory, including
    # the private directory of a linked worktree. State-root overrides cannot
    # create a second lock for the same checkout.
    checkout_lock = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "fleet-rotation.lock"))
    interrupted = checkout_lock.with_suffix(".interrupted")
    with checkout_lock.open("a") as locker:
        try:
            fcntl.flock(locker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RotationError("another Fleet run owns this checkout") from exc
        pending = None
        if interrupted.exists():
            pending = load(interrupted).get("checkpoint")
            if not isinstance(pending, str) or not Path(pending).is_absolute():
                raise RotationError("invalid interrupted-run marker; inspect it before starting another Fleet run")
        if args.abandon:
            state = load_state(path, repo, git(repo, "symbolic-ref", "HEAD"))
            if pending != str(path) and state["phase"] not in ("running", "blocked", "ready"):
                raise RotationError("only an unfinished run can be abandoned")
            state["phase"] = "abandoned"
            save(path, state)
            if pending == str(path):
                interrupted.unlink()
            print(f"Run {run_id} abandoned. Checkpoint retained at {path}")
            return 0
        if pending or any(load(saved).get("phase") == "running" for saved in directory.glob("*.json")):
            where = f": {pending}" if pending else ""
            raise RotationError(f"an interrupted run needs inspection and explicit abandonment{where}")
        branch = git(repo, "symbolic-ref", "HEAD")
        head = boundary(repo, branch)
        if args.resume:
            state = load_state(path, repo, branch)
            if state["phase"] != "ready":
                raise RotationError("only a ready checkpoint can resume; inspect the work and explicitly abandon an interrupted run")
            if state["head"] != head:
                raise RotationError("checkout no longer matches the saved checkpoint")
        else:
            state = {"version": 1, "repo": str(repo), "branch": branch, "head": head,
                     "harness": args.harness, "task": args.task, "checkpoint": None, "phase": "ready"}
            save(path, state)
        print(f"Fleet run {run_id}. Checkpoint: {path}", flush=True)
        return drive(repo, path, state, args, locker.fileno(), interrupted)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="fleet run", description="Run a coding task in bounded fresh sessions.")
    parser.add_argument("harness", choices=HARNESSES, nargs="?")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--resume", metavar="RUN")
    parser.add_argument("--abandon", metavar="RUN", help="retain an unfinished checkpoint and release its recovery hold")
    parser.add_argument("--max-sessions", type=int, default=6, help="fresh sessions per invocation (default: 6)")
    parser.add_argument("--timeout", type=int, default=1800, help="seconds per session (default: 1800)")
    # Options can occur between the two positionals.
    args = parser.parse_intermixed_args(argv)
    if not 1 <= args.max_sessions <= 32 or not 1 <= args.timeout <= 14400:
        parser.error("max-sessions must be 1–32 and timeout must be 1–14400 seconds")
    try:
        return execute(args, parser)
    except (RotationError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"fleet run: {exc}", file=sys.stderr)
        return 3


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
