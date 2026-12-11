#!/usr/bin/env python3
"""hermes-control — lets the Hermes agent answer a Telegram bot through the fleet
gateway's ``kind: command`` backend (job: fleet-gateway-hermes).

Hermes keeps its own gateway for everything it does itself; this is how the
fleet's bot reaches Hermes, the same way the other coding agents are reached.
Measured on the Hermes CLI (2026-12-11): ``chat -Q`` prints exactly the answer on
stdout (session notes go to stderr), and ``--continue NAME --create-if-missing``
keeps one conversation per name, so the gateway's per-chat id is the name.

Usage (argv templates live in gateway-hermes.yaml):

    hermes_control.py turn --session-id fleet-hermes-<chat> [--model M] <prompt>
    hermes_control.py check-model <model>
    hermes_control.py doctor

The prompt is the LAST argument and is passed as ``--query=<prompt>``, so a
message like ``--yolo`` reaches Hermes as text. No approval flag is passed: Hermes
decides. The only model is ``default`` (whatever Hermes is configured to use):
Hermes freezes a session's options when it is created, and ``-m`` on a chat with
history is refused (measured 2026-12-11).

Environment:

    HERMES_BIN               the hermes executable (default: PATH, ~/.local/bin)
    HERMES_GATEWAY_WORKDIR   cwd for every turn (default ~/steadfaste-fleet)

Exit codes: 0 ok, 1 refused (bad arguments or model name), 3 could not run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

REFUSED = 1
COULD_NOT_RUN = 3

_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_NO_SWITCH = ("this Hermes gateway cannot switch models yet; change Hermes's own "
              "model setting")


def hermes_bin() -> str:
    for cand in (os.environ.get("HERMES_BIN", ""), shutil.which("hermes") or "",
                 os.path.expanduser("~/.local/bin/hermes"),
                 os.path.expanduser("~/.hermes/bin/hermes")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _found() -> str:
    exe = hermes_bin()
    if not exe:
        print("hermes executable not found; set HERMES_BIN in the backend env",
              file=sys.stderr)
    return exe


def cmd_turn(args: list) -> int:
    if not args:
        raise ValueError("turn needs a prompt (the last argument)")
    rest, prompt = args[:-1], args[-1]
    opts = {"--session-id": "", "--model": ""}
    for i in range(0, len(rest), 2):
        if rest[i] not in opts or i + 1 >= len(rest):
            raise ValueError(f"unexpected argument {rest[i]!r}")
        opts[rest[i]] = rest[i + 1]
    session, model = opts["--session-id"], opts["--model"]
    if not _SESSION.match(session):
        raise ValueError(f"bad or missing session id {session!r}")
    if model not in ("", "default"):
        raise ValueError(f"{_NO_SWITCH} (asked for {model!r})")
    exe = _found()
    if not exe:
        return COULD_NOT_RUN
    argv = [exe, "chat", "-Q", "--continue", session, "--create-if-missing",
            "--source", "fleet-gateway"]
    argv.append(f"--query={prompt}")
    workdir = os.path.expanduser(
        os.environ.get("HERMES_GATEWAY_WORKDIR") or "~/steadfaste-fleet")
    sys.stdout.flush()
    try:
        os.chdir(workdir)
        if os.name == "nt":          # execv on Windows returns before the reply
            return subprocess.run(argv).returncode
        # Replace this process, so /stop and the turn timeout reach Hermes itself.
        os.execv(exe, argv)
    except OSError as e:
        print(f"could not start hermes in {workdir}: {e}", file=sys.stderr)
        return COULD_NOT_RUN


def cmd_check_model(args: list) -> int:
    if args == ["default"]:
        print("default is Hermes's configured model.")
        return 0
    print(_NO_SWITCH, file=sys.stderr)
    return REFUSED


def cmd_doctor(args: list) -> int:
    exe = _found()
    if not exe:
        return COULD_NOT_RUN
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True,
                           timeout=40)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"hermes --version did not run ({exe}): {e}", file=sys.stderr)
        return COULD_NOT_RUN
    if r.returncode != 0:
        print(f"hermes --version exited {r.returncode}: {r.stderr.strip()[:300]}",
              file=sys.stderr)
        return COULD_NOT_RUN
    print((r.stdout.strip().splitlines() or ["hermes runs"])[0])
    return 0


def main(argv: list) -> int:
    handlers = {"turn": cmd_turn, "check-model": cmd_check_model, "doctor": cmd_doctor}
    if not argv or argv[0] not in handlers:
        print(f"expected one of {sorted(handlers)}", file=sys.stderr)
        return REFUSED
    try:
        return handlers[argv[0]](argv[1:])
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
