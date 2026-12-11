#!/usr/bin/env python3
"""hermes-control — lets the Hermes agent answer a Telegram bot through the fleet
gateway's ``kind: command`` backend (job: fleet-gateway-hermes).

Hermes keeps its own gateway for everything it does itself; this is how the
fleet's bot reaches Hermes, the same way the other coding agents are reached.
It talks to ``hermes acp`` (JSON-RPC over stdio) because that is the Hermes
interface that reports tool calls, cancels a turn, compresses a session and
switches its model (measured: docs/evidence/hermes-acp-probe-2026-12-11.md).

Usage (argv templates live in gateway-hermes.yaml):

    hermes_control.py turn --session-id fleet-hermes-<chat> [--model M] <prompt>
    hermes_control.py compact --session-id fleet-hermes-<chat> [--model M]
    hermes_control.py check-model <model>
    hermes_control.py doctor

Tool calls go to stderr (the gateway's progress channel), the answer to stdout.
The prompt is the LAST argument and is only ever sent as message text. A request
for approval is refused and named in the answer: nobody can tap a button here yet.

Environment:

    HERMES_BIN               the hermes executable (default: PATH, ~/.local/bin)
    HERMES_GATEWAY_WORKDIR   cwd for every turn (default ~/steadfaste-fleet)
    HERMES_GATEWAY_STATE     chat → Hermes session map
                             (default ~/.steadfaste-fleet/state/hermes-gateway)

Exit codes: 0 ok, 1 refused (bad arguments or model name), 3 could not run.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

REFUSED = 1
COULD_NOT_RUN = 3
CANCEL_WAIT_S = 5          # below the gateway's own grace before it kills us

_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class AcpError(Exception):
    def __init__(self, message: str, detail: str = ""):
        super().__init__(f"{message}: {detail}" if detail else message)
        self.detail = detail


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


def _workdir() -> str:
    return os.path.expanduser(
        os.environ.get("HERMES_GATEWAY_WORKDIR") or "~/steadfaste-fleet")


# ── chat → session state ────────────────────────────────────────────────────

def _state_path(name: str) -> str:
    base = os.path.expanduser(os.environ.get("HERMES_GATEWAY_STATE")
                              or "~/.steadfaste-fleet/state/hermes-gateway")
    return os.path.join(base, f"{name}.json")


def _load(name: str) -> dict:
    try:
        with open(_state_path(name), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(name: str, data: dict) -> None:
    path = _state_path(name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def resolve_model(want: str, models: list, current: str):
    """A typed name → (the Hermes model id or None, the candidates seen).

    An exact id wins; otherwise the part after ``provider:``, preferring the
    provider the session is already on.
    """
    if want in models:
        return want, [want]
    matches = [m for m in models if m.split(":", 1)[-1] == want]
    provider = current.split(":", 1)[0] + ":"
    preferred = [m for m in matches if m.startswith(provider)]
    pick = preferred or matches
    if len(pick) == 1:
        return pick[0], pick
    near = matches or [m for m in models if want.lower() in m.lower()]
    return None, near[:8]


def _no_such_model(want: str, near: list) -> str:
    hint = f" Close matches: {', '.join(near)}" if near else ""
    return f"Hermes has no single model called {want!r}.{hint}"


# ── the protocol ────────────────────────────────────────────────────────────

class Acp:
    """One ``hermes acp`` process, in its own process group.

    Its own group so a /stop (which signals OUR group) lets us ask Hermes to cancel,
    which ends the commands it started, before anything is killed.
    """

    def __init__(self, exe: str, workdir: str):
        self.errors = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [exe, "acp"], cwd=workdir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.errors, start_new_session=True)
        self.next_id = 0
        self.session = ""
        self.prompting = False
        self.refused: list = []
        signal.signal(signal.SIGTERM, self._on_stop)
        if hasattr(signal, "SIGALRM"):
            signal.signal(signal.SIGALRM, self._give_up)

    def _on_stop(self, *_):
        if not self.prompting:
            self._give_up()
        self._send({"method": "session/cancel", "params": {"sessionId": self.session}})
        if hasattr(signal, "alarm"):
            signal.alarm(CANCEL_WAIT_S)

    def _give_up(self, *_):
        self.kill()
        raise SystemExit(0)

    def _send(self, message: dict) -> None:
        data = (json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode()
        # os.write, not the buffered object: _on_stop may interrupt another write.
        while data:
            data = data[os.write(self.proc.stdin.fileno(), data):]

    def request(self, method: str, params: dict, on_update=None) -> dict:
        self.next_id += 1
        want = self.next_id
        self._send({"id": want, "method": method, "params": params})
        for raw in iter(self.proc.stdout.readline, b""):
            try:
                message = json.loads(raw)
                incoming = message.get("method")
            except (ValueError, AttributeError):
                continue
            if incoming == "session/update":
                if on_update:
                    on_update((message.get("params") or {}).get("update") or {})
            elif incoming and "id" in message:
                self._answer(message)
            elif message.get("id") == want:
                error = message.get("error")
                if error:
                    raise AcpError(str(error.get("message", "error")),
                                   str((error.get("data") or {}).get("details", "")))
                return message.get("result") or {}
        self.errors.seek(0)
        tail = " ".join(self.errors.read()[-400:].decode("utf-8", "replace").split())
        raise AcpError(f"hermes acp stopped during {method}", tail)

    def _answer(self, message: dict) -> None:
        if message["method"] == "session/request_permission":
            call = (message.get("params") or {}).get("toolCall") or {}
            self.refused.append(str(call.get("title") or "an action"))
            self._send({"id": message["id"],
                        "result": {"outcome": {"outcome": "cancelled"}}})
        else:
            self._send({"id": message["id"],
                        "error": {"code": -32601, "message": "not supported"}})

    def open(self, name: str, workdir: str) -> dict:
        """Resume this chat's session, or start one. Returns the saved state."""
        self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        state, info = _load(name), None
        if state.get("acp"):
            try:                      # history is replayed here; we do not listen
                info = self.request("session/resume", {
                    "sessionId": state["acp"], "cwd": workdir, "mcpServers": []})
                self.session = state["acp"]
            except AcpError as e:
                if e.detail != "not_found":
                    raise             # do not drop a chat's history over a hiccup
                print("💬 the previous Hermes session is gone; starting a new one",
                      file=sys.stderr, flush=True)
        if info is None:
            info = self.request("session/new", {"cwd": workdir, "mcpServers": []})
            self.session = info.get("sessionId", "")
            if not self.session:
                raise AcpError("hermes acp returned no session id")
            state = {"acp": self.session,
                     "default": (info.get("models") or {}).get("currentModelId", "")}
            _save(name, state)
        models = info.get("models") or {}
        self.current = str(models.get("currentModelId") or "")
        self.models = [str(m.get("modelId")) for m in models.get("availableModels") or []]
        if self.models:
            _save("models", {"current": self.current, "models": self.models})
        return state

    def set_model(self, model: str, state: dict) -> None:
        if model in ("", "default"):
            want = state.get("default", "")
        else:
            want, near = resolve_model(model, self.models, self.current)
            if want is None:
                raise ValueError(_no_such_model(model, near))
        if want and want != self.current:
            self.request("session/set_model",
                         {"sessionId": self.session, "modelId": want})

    def prompt(self, text: str) -> int:
        said: list = []
        pending: list = []

        def on_update(update: dict) -> None:
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                chunk = (update.get("content") or {}).get("text", "")
                said.append(chunk)
                pending.append(chunk)
            elif kind == "tool_call":
                remark = " ".join("".join(pending).split())
                if remark:
                    print(f"💬 {remark[:120]}", file=sys.stderr)
                pending.clear()
                title = " ".join(str(update.get("title") or "tool").split())
                print(f"🔧 {title[:120]}", file=sys.stderr, flush=True)

        self.prompting = True
        result = self.request("session/prompt", {
            "sessionId": self.session,
            "prompt": [{"type": "text", "text": text}]}, on_update)
        self.prompting = False
        if result.get("stopReason") == "cancelled":
            return 0
        answer = ("".join(pending).strip() or "".join(said).strip())
        if self.refused:
            answer += ("\n\n⛔ Refused (needs approval, which this bot cannot ask "
                       "for yet): " + "; ".join(self.refused))
        if answer.strip():
            print(answer.strip(), flush=True)
        elif result.get("stopReason") != "end_turn":
            print(f"hermes ended the turn: {result.get('stopReason')}", file=sys.stderr)
            return COULD_NOT_RUN
        return 0

    def kill(self) -> None:
        killpg = getattr(os, "killpg", None)
        try:
            if killpg:
                killpg(self.proc.pid, signal.SIGKILL)
            else:
                self.proc.kill()
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=CANCEL_WAIT_S)
        except (OSError, subprocess.TimeoutExpired):
            self.kill()


# ── commands ────────────────────────────────────────────────────────────────

def _options(args: list) -> tuple:
    opts = {"--session-id": "", "--model": ""}
    for i in range(0, len(args), 2):
        if args[i] not in opts or i + 1 >= len(args):
            raise ValueError(f"unexpected argument {args[i]!r}")
        opts[args[i]] = args[i + 1]
    session = opts["--session-id"]
    if not _SESSION.match(session):
        raise ValueError(f"bad or missing session id {session!r}")
    return session, opts["--model"]


def _run(name: str, model: str, text: str) -> int:
    exe = _found()
    if not exe:
        return COULD_NOT_RUN
    workdir = os.path.abspath(_workdir())
    try:
        acp = Acp(exe, workdir)
    except OSError as e:
        print(f"could not start hermes in {workdir}: {e}", file=sys.stderr)
        return COULD_NOT_RUN
    try:
        state = acp.open(name, workdir)
        acp.set_model(model, state)
        return acp.prompt(text)
    except (AcpError, OSError) as e:
        if text == "/compress" and getattr(e, "detail", "") == "request_failed":
            # Hermes 0.23.2 marks a session ended when its client disconnects and
            # then refuses to compress an ended session (evidence doc).
            print("Hermes refused to compress this chat (request_failed). It does that "
                  "for a chat it has already closed once; /new starts a fresh one.",
                  file=sys.stderr)
        else:
            print(f"hermes: {e}", file=sys.stderr)
        return COULD_NOT_RUN
    finally:
        acp.close()


def cmd_turn(args: list) -> int:
    if not args:
        raise ValueError("turn needs a prompt (the last argument)")
    session, model = _options(args[:-1])
    return _run(session, model, args[-1])


def cmd_compact(args: list) -> int:
    session, model = _options(args)
    if not _load(session).get("acp"):
        print("Nothing to compact: this chat has no history yet.")
        return 0
    return _run(session, model, "/compress")


def cmd_check_model(args: list) -> int:
    if len(args) != 1:
        raise ValueError("check-model needs one model name")
    if args[0] == "default":
        print("default is the model Hermes started this chat on.")
        return 0
    cache = _load("models")
    if not cache.get("models"):
        print("not checked: Hermes reports its models once a first message has run",
              file=sys.stderr)
        return COULD_NOT_RUN
    found, near = resolve_model(args[0], cache["models"], cache.get("current", ""))
    if found is None:
        print(_no_such_model(args[0], near), file=sys.stderr)
        return REFUSED
    print(found)
    return 0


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
    handlers = {"turn": cmd_turn, "compact": cmd_compact,
                "check-model": cmd_check_model, "doctor": cmd_doctor}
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
