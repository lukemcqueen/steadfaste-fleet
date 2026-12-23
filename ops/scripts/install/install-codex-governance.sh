#!/usr/bin/env bash
# Register the fleet write gate as a Codex PreToolUse hook.
#
# Surface: ${CODEX_HOME:-~/.codex}/hooks.json, Codex's documented user hook file. config.toml is
# never edited here. Codex's own `hooks/list` app-server call reads back what it actually loaded.
#
# TRUST IS THE OPERATOR'S STEP. Codex SKIPS a new or changed user hook until a person trusts it
# (run `codex`, then /hooks). This script never writes that trust: until it is given, the gate is
# registered but NOT ACTIVE, and both modes below say so.
#
# Modes:
#   (no flag) - register (idempotent; the user's other hooks are kept; backup before a change).
#               exit 0 = registered, even if not trusted yet; 1 = could not register
#   --check   - changes no config. exit 0 ONLY when Codex reports the hook enabled and trusted
#   --remove  - remove only our hook
#
# An absent codex CLI is not a fault (exit 0). A codex older than MIN_VERSION is refused: that a
# crashed or timed-out hook blocks (onFailure="block") was verified on that version only
# (docs/evidence/write-gate-codex-probe-2026-12-23.txt).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

MIN_VERSION="0.179.0"
usage() { echo "Usage: $(basename "$0") [--check|--remove]"; }
MODE="add"
case "${1:-}" in
  "") ;;
  --check) MODE="check" ;;
  --remove) MODE="remove" ;;
  --help|-h) usage; exit 0 ;;
  *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then echo "ERROR: unexpected argument: $2" >&2; usage >&2; exit 2; fi

CODEX_BIN="$(resolve_cli codex || true)"
if [[ -z "${CODEX_BIN}" && "${MODE}" != "remove" ]]; then
  echo "codex write gate: codex not found - nothing to wire, nothing verified (not a fault)."
  exit 0
fi
PY="${FLEET_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
if [[ ! -x "${PY}" ]]; then PY="$(resolve_python || true)"; fi
if [[ -z "${PY}" ]]; then echo "ERROR: codex write gate: no python3 found" >&2; exit 1; fi

HOOK="${HOME}/.steadfaste-fleet/harnesses/codex/write-gate-hook.py"
CORE="${HOME}/.steadfaste-fleet/scripts/lib/write-gate.py"
if [[ "${MODE}" == "add" ]]; then
  # A registered hook whose files are missing blocks every shell call, so never register one.
  for f in "${HOOK}" "${CORE}"; do
    if [[ ! -f "${f}" ]]; then
      echo "ERROR: codex write gate NOT registered: ${f} is not deployed (run fleet-update.sh)" >&2
      exit 1
    fi
  done
fi
HOOK_CMD="$(printf '%q %q' "${PY}" "${HOOK}") || exit 2"

export MODE MIN_VERSION CODEX_BIN HOOK_CMD
export HOOKS_JSON="${CODEX_HOME:-${HOME}/.codex}/hooks.json"
"${PY}" - <<'PY'
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time

mode, cli, command = os.environ["MODE"], os.environ["CODEX_BIN"], os.environ["HOOK_CMD"]
path = os.path.realpath(os.environ["HOOKS_JSON"])
OURS = "harnesses/codex/write-gate-hook.py"
MATCHER = "^(Bash|apply_patch)$"
# Above the hook's own 25 s bound, so a slow gate is refused by the hook, with a reason.
HANDLER = {"type": "command", "command": command, "timeout": 40, "onFailure": "block"}


def fail(msg):
    print(f"ERROR: codex write gate: {msg}", file=sys.stderr)
    sys.exit(1)


def load():
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        groups = data.get("hooks", {}).get("PreToolUse", [])
        if not isinstance(groups, list) or not all(isinstance(g.get("hooks", []), list) for g in groups):
            raise ValueError("hooks.PreToolUse is not a list of matcher groups")
    except (OSError, ValueError, AttributeError) as exc:
        fail(f"cannot use {path}: {exc} - left untouched")
    return data


def ours(handler):
    return isinstance(handler, dict) and OURS in str(handler.get("command", ""))


def save(data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        backup = f"{path}.bak-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}"
        shutil.copy2(path, backup)
        print(f"  backup: {backup}")
    if not data:
        os.unlink(path)
        return
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".hooks.json.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    if os.path.exists(path):
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def check_version():
    try:
        out = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"codex --version failed: {exc}")
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    need = os.environ["MIN_VERSION"]
    if not match or tuple(map(int, match.groups())) < tuple(map(int, need.split("."))):
        fail(f"needs codex >= {need} (a failing hook must block); found {out.strip() or 'no version'!r}")


def loaded_state():
    """(ok, text) from Codex's own hooks/list, the only proof that the hook will run."""
    try:
        proc = subprocess.Popen([cli, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError as exc:
        return False, f"COULD NOT VERIFY: {exc}"
    deadline, buf, reply = time.monotonic() + 30, b"", None
    try:
        for msg in ({"id": 0, "method": "initialize",
                     "params": {"clientInfo": {"name": "fleet-write-gate", "version": "1"}}},
                    {"method": "initialized"},
                    {"id": 1, "method": "hooks/list", "params": {"cwds": [os.path.dirname(path)]}}):
            proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
        while reply is None:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                return False, "COULD NOT VERIFY: codex app-server did not answer in 30 s"
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return False, "COULD NOT VERIFY: codex app-server closed without answering"
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for line in lines:
                item = json.loads(line) if line.strip() else {}
                if item.get("id") == 1:
                    reply = item
        entries = reply["result"]["data"]
        hooks = [h for e in entries for h in e["hooks"] if h.get("command") == command]
        problems = "; ".join(str(x) for e in entries for x in e["errors"] + e["warnings"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return False, f"COULD NOT VERIFY: unexpected hooks/list answer ({type(exc).__name__}: {exc})"
    finally:
        proc.kill()
        proc.wait()
    if not hooks:
        return False, f"NOT ACTIVE: Codex did not load the hook. {problems}".rstrip()
    trust, enabled = hooks[0].get("trustStatus"), hooks[0].get("enabled")
    if enabled and trust in ("trusted", "managed"):
        return True, f"ACTIVE: Codex reports the hook enabled and {trust}"
    return False, (f"NOT ACTIVE: Codex reports enabled={enabled} trust={trust} and SKIPS the hook. "
                   "Operator step: run `codex`, open /hooks, trust the fleet write gate.")


if mode != "remove":
    check_version()
data = load()
groups = data.get("hooks", {}).get("PreToolUse", [])
found = [(g, h) for g in groups for h in g.get("hooks", []) if ours(h)]
current = len(found) == 1 and found[0][1] == HANDLER and found[0][0].get("matcher") == MATCHER

if mode == "remove":
    if not found:
        print(f"codex write gate: not registered in {path} - nothing to remove")
        sys.exit(0)
    last = max(i for i, g in enumerate(groups) if any(ours(h) for h in g.get("hooks", [])))
    if last < len(groups) - 1:
        print("  note: Codex keys hook trust by position; your PreToolUse hooks listed after ours "
              "may need to be trusted again (/hooks)")
    kept = []
    for g in groups:
        left = [h for h in g.get("hooks", []) if not ours(h)]
        if len(left) == len(g.get("hooks", [])):
            kept.append(g)
        elif left:
            kept.append(dict(g, hooks=left))
    if kept:
        data["hooks"]["PreToolUse"] = kept
    else:
        del data["hooks"]["PreToolUse"]
        if not data["hooks"]:
            del data["hooks"]
    save(data)
    print(f"codex write gate: removed from {path}")
    sys.exit(0)

if mode == "add":
    if current:
        print(f"codex write gate: already registered in {path}")
    else:
        # Update in place when present, else append: Codex keys trust by position, so moving a
        # group would un-trust the user's hooks after it.
        if len(found) == 1 and len(found[0][0]["hooks"]) == 1:
            found[0][0].update(matcher=MATCHER, hooks=[HANDLER])
        else:
            for g, h in found:
                g["hooks"].remove(h)
            touched = [id(g) for g, _ in found]
            groups = [g for g in groups if g.get("hooks") or id(g) not in touched]
            groups.append({"matcher": MATCHER, "hooks": [HANDLER]})
            data.setdefault("hooks", {})["PreToolUse"] = groups
        save(data)
        print(f"codex write gate: registered in {path}")
elif not current:
    state = "registered but DIFFERS from this version" if found else "NOT registered"
    print(f"codex write gate: {state} in {path}")
    sys.exit(1)

ok, text = loaded_state()
print(f"codex write gate: {text}")
sys.exit(0 if ok or mode == "add" else 1)
PY
