#!/usr/bin/env bash
# install-claude-usage-defaults.sh — fleet-wide Claude Code usage defaults.
#
# Operator decision 2026-12-09 (task_event #472; made mandatory the same day):
# every fleet host running Claude Code defaults to model "opusplan" (Opus plans,
# Sonnet executes), runs subagents on Sonnet (CLAUDE_CODE_SUBAGENT_MODEL=sonnet,
# operator 2026-12-09), compacts sooner (CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000) and
# never Reads bulky generated files. Merge only: an explicit user model or subagent
# model wins, a
# smaller compact window wins, existing deny rules and every other key are kept.
# CLAUDE_CODE_MAX_CONTEXT_TOKENS is a model-window override for custom endpoints
# (Claude Code env-vars docs) and is never touched.
#
# Run by install-claude-governance.sh, which fleet-update.sh runs on EVERY update.
# macOS + Linux; bash 3.2. Idempotent.
#
# Presence: claude_code_present() from mcp-surface.inc.sh — the one rule every Claude
# installer and the doctor share. It holds under a minimal launchd/systemd/cron PATH.
#
# The merge goes through ops/scripts/lib/claude_settings.py: strict load (an unusable file
# is left untouched, exit 3), atomic write keeping the file's mode, and a backup
# (settings.json.bak.usage-defaults) only when something changes.
#
# EXIT CODES
#   0  applied, already present, or Claude Code is not installed (nothing to do)
#   2  usage error
#   3  COULD NOT APPLY — no python3, or settings.json is unreadable / not a JSON
#      object (left untouched). Callers report it; it is never a silent success.
set -uo pipefail

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
  *) echo "install-claude-usage-defaults: unknown option: $1" >&2; exit 2 ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Repo layout (ops/scripts/install) and deployed layout (~/.steadfaste-fleet/scripts)
# both keep the helper beside this script (fleet-update.sh registers it there).
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

if ! claude_code_present; then
  echo "claude usage defaults: Claude Code is not installed on this host — nothing to do"
  exit 0
fi

PY="$(resolve_python || true)"
if [[ -z "$PY" ]]; then
  echo "claude usage defaults: COULD NOT APPLY — no python3 found (PATH, /opt/homebrew/bin, /usr/local/bin, /usr/bin)" >&2
  exit 3
fi

LIB="$(claude_settings_lib_dir || true)"
if [[ -z "$LIB" ]]; then
  echo "claude usage defaults: COULD NOT APPLY — claude_settings.py not found (run fleet update)" >&2
  exit 3
fi

"$PY" - "$LIB" "${HOME}/.claude/settings.json" <<'PYEOF'
from pathlib import Path
import sys

sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]).parent)]
import claude_settings as cs  # noqa: E402
from fleet_lib.context_budget import COMPACT_AT_TOKENS as WINDOW  # noqa: E402

path = sys.argv[2]
MODEL = "opusplan"
SUBAGENT_MODEL = "sonnet"
DENY = ["Read(node_modules/**)", "Read(.venv/**)", "Read(__pycache__/**)", "Read(dist/**)",
        "Read(*.min.js)", "Read(package-lock.json)", "Read(yarn.lock)", "Read(pnpm-lock.yaml)",
        "Read(poetry.lock)", "Read(uv.lock)", "Read(Cargo.lock)"]

try:
    data = cs.load(path)
    changed = []
    if "model" not in data:
        data["model"] = MODEL
        changed.append(f"model={MODEL}")
    env = cs.child(data, "env", path)
    cur = env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    if cur is None:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(WINDOW)
        changed.append(f"compact window={WINDOW}")
    else:
        try:
            if int(str(cur).strip()) > WINDOW:
                env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(WINDOW)
                changed.append(f"compact window {cur}->{WINDOW}")
        except ValueError:
            print(f"claude usage defaults: note — CLAUDE_CODE_AUTO_COMPACT_WINDOW={cur!r} "
                  "is not an integer, left alone")
    if "CLAUDE_CODE_SUBAGENT_MODEL" not in env:
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = SUBAGENT_MODEL
        changed.append(f"subagent model={SUBAGENT_MODEL}")
    deny = cs.child_list(cs.child(data, "permissions", path), "deny", path + " permissions")
    added = [r for r in DENY if r not in deny]
    deny.extend(added)
    if added:
        changed.append(f"{len(added)} Read deny rule(s)")
    if changed and cs.save(path, data, "usage-defaults"):
        print("Usage defaults applied: " + ", ".join(changed))
    else:
        print("claude usage defaults: usage defaults already present")
except cs.SettingsError as exc:
    print(f"claude usage defaults: COULD NOT APPLY — {exc}", file=sys.stderr)
    sys.exit(3)
PYEOF
