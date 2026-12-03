#!/usr/bin/env python3
"""claude-control — the harness adapter that lets Claude Code answer a Telegram bot
through the fleet gateway's ``kind: command`` backend.

WHY THIS FILE EXISTS. The gateway runs one argv per turn and takes stdout as the
reply. Claude Code can do that (``claude -p``), but three of its rules do not fit
the generic ``session_args`` template, so they live here instead of in gateway code:

- ``--session-id`` must be a UUID, and the gateway's ids are ``fleet-<agent>-<chat>``.
  The id is mapped through uuid5 (fixed namespace), so it stays deterministic and a
  chat keeps its conversation across gateway restarts.
- ``--session-id`` REFUSES an id that already exists ("Session ID … is already in
  use", measured on claude 2.1.335). Continuing needs ``--resume``. The turn
  therefore looks for the transcript first: resume if it exists, create if not.
- ``/compact`` works headless (``claude -p --resume <id> /compact``) but prints
  nothing. The proof that it ran is a NEW ``compact_boundary`` record in the
  transcript, which carries the before/after token counts.

ONE IMPLEMENTATION, A THIN WAY IN. No policy here. The gateway decides when to
compact, which model a chat uses and what a session is. This file only decides how
to say it to ``claude``.

Usage (argv templates live in gateway.yaml):

    claude-control turn    --session-id fleet-claude-<chat> --model M  <prompt>
    claude-control compact --session-id fleet-claude-<chat> --model M
    claude-control check-model <model>

``turn`` takes the prompt as the LAST argv element, which the gateway always
appends. It is never parsed as an option, so a message like ``-h`` or
``--help me`` reaches Claude as text.

Environment:

    CLAUDE_BIN                        the claude executable (default: PATH, then Homebrew)
    CLAUDE_GATEWAY_WORKDIR            cwd for every turn (default ~/steadfaste-fleet)
    CLAUDE_GATEWAY_PERMISSION_MODE    default ``auto`` (operator decision, 2026-12-03)
    CLAUDE_PROJECTS_DIR               where transcripts live (default ~/.claude/projects)

Every claude it starts gets ``CLAUDE_GATEWAY_TURN=1``. Hooks inherit that, so a
Stop hook that pings Telegram can tell a gateway turn (the reply is already in the
chat) from a desk session.

Exit codes (fleet convention):

    0  ok (verdict / answer on stdout)
    1  a NEGATIVE answer — unknown model, compaction refused or wrote nothing
    3  COULD NOT RUN — claude missing, timed out; never success, never a refusal
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import uuid

REFUSED = 1
COULD_NOT_RUN = 3

# Fixed forever: changing it would silently start a new conversation in every chat.
SESSION_NAMESPACE = uuid.UUID("6f1c2d0e-4b7a-5e39-9c41-7a1f3b2c8d55")

MODEL_ALIASES = {"fable", "opus", "sonnet", "haiku", "default", "opusplan"}
_MODEL_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*(\[1m\])?$")
_ALIAS = re.compile(r"^([a-z]+)(\[1m\])?$")

COMPACT_TIMEOUT_S = 420


# ── pure helpers (unit-tested) ───────────────────────────────────────────

def claude_session_uuid(fleet_session_id: str) -> str:
    """fleet-claude-<chat>[-gN] → a stable UUID string (``claude`` requires a UUID)."""
    if not fleet_session_id:
        raise ValueError("empty session id")
    return str(uuid.uuid5(SESSION_NAMESPACE, fleet_session_id))


def projects_dir() -> str:
    return os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.expanduser("~/.claude/projects")


def transcript_path(session_uuid: str) -> str:
    """The transcript for this session in ANY project dir, or ''.

    Searched rather than derived: Claude Code's cwd → directory encoding is its own
    business (it is not only '/' → '-'), and a uuid is unique across projects.
    Searching EVERY project dir is correct, not just the work dir's: `--resume <uuid>`
    resolves a session created under another cwd (measured — probe 4 in
    docs/evidence/claude-telegram-gateway-2026-12-03/claude-cli-session-probes.txt),
    so a changed CLAUDE_GATEWAY_WORKDIR still continues the chat.
    """
    hits = sorted(glob.glob(os.path.join(glob.escape(projects_dir()), "*",
                                         f"{session_uuid}.jsonl")))
    return hits[0] if hits else ""


def valid_model(name: str) -> bool:
    m = (name or "").strip()
    alias = _ALIAS.match(m)
    if alias and alias.group(1) in MODEL_ALIASES:
        return True
    return bool(_MODEL_ID.match(m))


def compact_boundaries(path: str) -> list:
    """compactMetadata of every compact_boundary in a transcript, oldest first."""
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if '"compact_boundary"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
                    out.append(rec.get("compactMetadata") or {})
    except OSError:
        pass
    return out


def claude_bin() -> str:
    for cand in (os.environ.get("CLAUDE_BIN", ""), shutil.which("claude") or "",
                 "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
                 os.path.expanduser("~/.local/bin/claude")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def workdir() -> str:
    return os.path.expanduser(os.environ.get("CLAUDE_GATEWAY_WORKDIR") or "~/steadfaste-fleet")


def base_argv(exe: str, session_uuid: str, model: str, resume: bool) -> list:
    argv = [exe, "-p", "--output-format", "text",
            "--permission-mode", os.environ.get("CLAUDE_GATEWAY_PERMISSION_MODE") or "auto"]
    if model:
        argv += ["--model", model]
    argv += (["--resume", session_uuid] if resume else ["--session-id", session_uuid])
    return argv


def parse_opts(args: list, *, trailing_prompt: bool) -> tuple:
    """--session-id/--model options, and (when asked) the LAST element as the prompt."""
    prompt = None
    if trailing_prompt:
        if not args:
            raise ValueError("turn needs a prompt (the last argument)")
        args, prompt = args[:-1], args[-1]
    opts = {"session-id": "", "model": ""}
    i = 0
    while i < len(args):
        key = args[i][2:] if args[i].startswith("--") else ""
        if key not in opts or i + 1 >= len(args):
            raise ValueError(f"unexpected argument {args[i]!r}")
        opts[key] = args[i + 1]
        i += 2
    return opts, prompt


def _child_env() -> dict:
    env = dict(os.environ)
    env["CLAUDE_GATEWAY_TURN"] = "1"
    return env


# ── subcommands ──────────────────────────────────────────────────────────

def cmd_turn(args: list) -> int:
    opts, prompt = parse_opts(args, trailing_prompt=True)
    if prompt.strip().split("@")[0].lower() == "/stop":
        # The gateway already answered "🛑 /stop sent …" and dropped the queue; a
        # synchronous CLI turn is never running when this arrives, so there is
        # nothing to stop — and starting a model turn to say so would cost money.
        return 0
    exe = claude_bin()
    if not exe:
        print("claude executable not found (set CLAUDE_BIN)", file=sys.stderr)
        return COULD_NOT_RUN
    sid = claude_session_uuid(opts["session-id"]) if opts["session-id"] else ""
    if sid:
        argv = base_argv(exe, sid, opts["model"], resume=bool(transcript_path(sid)))
    else:
        argv = base_argv(exe, "", opts["model"], resume=False)[:-2]
    argv.append(prompt)
    try:
        proc = subprocess.run(argv, cwd=workdir(), env=_child_env(),
                              stdin=subprocess.DEVNULL)
    except OSError as e:
        print(f"could not run claude: {e}", file=sys.stderr)
        return COULD_NOT_RUN
    if proc.returncode != 0:
        # A failed `claude -p` (API/auth error, a crash, a signal) is a turn that did
        # not RUN — never a refusal. claude's own exit 1 would read as "1 = negative
        # answer" under this file's contract, and a signal's negative code would leave
        # the convention entirely (-15 → 241). Whatever it printed is already relayed.
        how = (f"killed by signal {-proc.returncode}" if proc.returncode < 0
               else f"exited {proc.returncode}")
        print(f"claude {how}", file=sys.stderr)
        return COULD_NOT_RUN
    return 0


def cmd_compact(args: list) -> int:
    opts, _ = parse_opts(args, trailing_prompt=False)
    if not opts["session-id"]:
        print("compact needs --session-id", file=sys.stderr)
        return REFUSED
    sid = claude_session_uuid(opts["session-id"])
    path = transcript_path(sid)
    if not path:
        print("this chat has no conversation yet — nothing to compact.")
        return 0
    exe = claude_bin()
    if not exe:
        print("claude executable not found (set CLAUDE_BIN)", file=sys.stderr)
        return COULD_NOT_RUN
    before = len(compact_boundaries(path))
    argv = base_argv(exe, sid, opts["model"], resume=True) + ["/compact"]
    try:
        proc = subprocess.run(argv, cwd=workdir(), env=_child_env(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=COMPACT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"timed out after {COMPACT_TIMEOUT_S}s", file=sys.stderr)
        return COULD_NOT_RUN
    except OSError as e:
        print(f"could not run claude: {e}", file=sys.stderr)
        return COULD_NOT_RUN
    detail = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode != 0:
        # Same rule as `turn`: a claude that failed or was killed did not RUN the
        # compaction — that is COULD_NOT_RUN, never "the agent refused it".
        how = (f"killed by signal {-proc.returncode}" if proc.returncode < 0
               else f"exited {proc.returncode}")
        print(f"claude {how}{': ' + detail if detail else ''}", file=sys.stderr)
        return COULD_NOT_RUN
    after = compact_boundaries(path)
    if len(after) <= before:
        # It ran and wrote no new boundary: a genuine negative answer.
        print(f"compaction did not happen (no new compact boundary)"
              f"{': ' + detail if detail else ''}", file=sys.stderr)
        return REFUSED
    meta = after[-1]
    pre, post = meta.get("preTokens"), meta.get("postTokens")
    if isinstance(pre, int) and isinstance(post, int):
        print(f"context compacted: {pre:,} → {post:,} tokens.")
    else:
        print("context compacted.")
    return 0


def cmd_check_model(args: list) -> int:
    if len(args) != 1:
        print("usage: check-model <model>", file=sys.stderr)
        return REFUSED
    if valid_model(args[0]):
        print(f"{args[0]} is a Claude model name.")
        return 0
    print(f"{args[0]!r} is not a Claude model: use an alias "
          f"({', '.join(sorted(MODEL_ALIASES - {'default', 'opusplan'}))}) "
          "or a full id like claude-opus-5-5.", file=sys.stderr)
    return REFUSED


def main(argv: list) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return REFUSED
    sub, rest = argv[0], argv[1:]
    handlers = {"turn": cmd_turn, "compact": cmd_compact, "check-model": cmd_check_model}
    if sub not in handlers:
        print(f"unknown subcommand {sub!r}; expected one of {sorted(handlers)}",
              file=sys.stderr)
        return REFUSED
    try:
        return handlers[sub](rest)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
