#!/usr/bin/env python3
"""Operator CLI: grant, revoke, list cross-project session-store access.

Policy and residuals: ops/scripts/lib/session-store-guard.py. Grants are time-boxed (default 1h,
max 24h), bound to a requester (the project slug or harness asking, or `*`), and logged.

  fleet-session-access.py grant --target <project-slug|store> --requester <slug|harness|*> \
        [--for 1h] --reason "why"
  fleet-session-access.py revoke --target <t> [--requester <r>]
  fleet-session-access.py list

Run it yourself, in a terminal. It refuses when stdin/stdout is not a TTY or an agent harness
marker is set — a deterrent for accidental self-approval, not a boundary (residual r3).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

LIB = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "session-store-guard.py"
AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "HERMES_SESSION_ID", "HERMES_HOME_SESSION",
             "CODEX_SANDBOX", "CODEX_HOME_SESSION", "OPENCODE", "PI_SESSION")
MAX_SECONDS = 24 * 3600


def load_guard(path: Path = LIB):
    spec = importlib.util.spec_from_file_location("session_store_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)([smh])", text.strip())
    if not m:
        raise ValueError("duration like 30m, 1h, 3600s")
    secs = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]
    if not 0 < secs <= MAX_SECONDS:
        raise ValueError("duration must be positive and at most 24h")
    return secs


def refuse_agent(stdin_tty: bool, stdout_tty: bool, env) -> str:
    if not (stdin_tty and stdout_tty):
        return "needs an interactive terminal (stdin and stdout must be a TTY)"
    marker = [k for k in AGENT_ENV if env.get(k)]
    if marker:
        return f"running under an agent harness ({', '.join(marker)}); the operator runs this"
    return ""


def write_grants(guard, grants: list) -> None:
    guard.STATE.mkdir(parents=True, exist_ok=True)
    tmp = guard.GRANTS.with_suffix(".tmp")
    tmp.write_text(json.dumps(grants, indent=2) + "\n")
    os.replace(tmp, guard.GRANTS)


def run(argv, guard=None, stdin_tty=None, stdout_tty=None, env=None, now=None) -> int:
    ap = argparse.ArgumentParser(prog="fleet-session-access")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grant")
    g.add_argument("--target", required=True)
    g.add_argument("--requester", required=True)
    g.add_argument("--for", dest="dur", default="1h")
    g.add_argument("--reason", required=True)
    r = sub.add_parser("revoke")
    r.add_argument("--target", required=True)
    r.add_argument("--requester")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    guard = guard or load_guard()
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    if args.cmd == "list":
        for e in guard.load_grants(now):
            left = int((float(e["expires"]) - now) / 60)
            print(f"{e['target']}  requester={e['requester']}  {left}m left  — {e.get('reason', '')}")
        return 0
    why = refuse_agent(sys.stdin.isatty() if stdin_tty is None else stdin_tty,
                       sys.stdout.isatty() if stdout_tty is None else stdout_tty, env)
    if why:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    grants = guard.load_grants(now)
    if args.cmd == "grant":
        secs = parse_duration(args.dur)
        grants = [e for e in grants if not (e["target"].casefold() == args.target.casefold()
                                            and e["requester"] == args.requester)]
        grants.append({"target": args.target, "requester": args.requester,
                       "expires": now + secs, "granted_at": now, "reason": args.reason})
        print(f"granted {args.target} to {args.requester} for {args.dur}")
    else:
        grants = [e for e in grants if not (e["target"].casefold() == args.target.casefold()
                                            and args.requester in (None, e["requester"]))]
        print(f"revoked {args.target}")
    write_grants(guard, grants)
    guard._log({"decision": args.cmd, "target": args.target,
                "requester": getattr(args, "requester", None)})
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
