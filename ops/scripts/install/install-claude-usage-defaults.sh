#!/usr/bin/env bash
# install-claude-usage-defaults.sh — fleet-wide Claude Code usage defaults.
#
# Operator decision 2026-12-09 (task_event #472; made mandatory the same day):
# every fleet host running Claude Code defaults to model "opusplan" (Opus plans,
# Sonnet executes), compacts sooner (CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000) and
# never Reads bulky generated files. Merge only: an explicit user model wins, a
# smaller compact window wins, existing deny rules and every other key are kept.
# CLAUDE_CODE_MAX_CONTEXT_TOKENS is a model-window override for custom endpoints
# (Claude Code env-vars docs) and is never touched.
#
# Run by fleet-update.sh's harness installer loop on EVERY update, and by
# install-claude-governance.sh. Presence gate: a host with neither ~/.claude nor
# a `claude` CLI is a no-op (exit 0), unless --force. Idempotent.
set -uo pipefail
FORCE=0
[[ "${1:-}" == "--force" ]] && FORCE=1
CLAUDE_SETTINGS="${HOME}/.claude/settings.json"
if [[ "$FORCE" != "1" && ! -d "${HOME}/.claude" ]] && ! command -v claude >/dev/null 2>&1; then
  echo "claude usage defaults: Claude Code not present on this host — nothing to do"
  exit 0
fi
PY_CMD="${PY_CMD:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
[[ -x "${PY_CMD%% *}" ]] || PY_CMD="python3"
mkdir -p "${HOME}/.claude"
[[ -f "$CLAUDE_SETTINGS" ]] && cp -p "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.usage-defaults"
"$PY_CMD" - "$CLAUDE_SETTINGS" <<'PYEOF'
import json, os, sys
path = sys.argv[1]
DENY = ["Read(node_modules/**)", "Read(.venv/**)", "Read(__pycache__/**)", "Read(dist/**)",
        "Read(*.min.js)", "Read(package-lock.json)", "Read(yarn.lock)", "Read(pnpm-lock.yaml)",
        "Read(poetry.lock)", "Read(uv.lock)", "Read(Cargo.lock)"]
data = {}
if os.path.exists(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"usage defaults: SKIPPED, cannot parse {path}: {exc}", file=sys.stderr)
        sys.exit(0)
if not isinstance(data, dict):
    print(f"usage defaults: SKIPPED, {path} is not a JSON object", file=sys.stderr)
    sys.exit(0)
changed = []
notes = []
if "model" not in data:
    data["model"] = "opusplan"
    changed.append("model=opusplan")
env = data.get("env")
if not isinstance(env, dict):
    env = data["env"] = {}
cur = env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
if cur is None:
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "200000"
    changed.append("compact window=200000")
else:
    try:
        if int(str(cur).strip()) > 200000:
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "200000"
            changed.append(f"compact window {cur}->200000")
    except ValueError:
        notes.append(f"CLAUDE_CODE_AUTO_COMPACT_WINDOW={cur!r} is not an integer, left alone")
perms = data.get("permissions")
if not isinstance(perms, dict):
    perms = data["permissions"] = {}
deny = perms.get("deny")
if not isinstance(deny, list):
    deny = perms["deny"] = []
added = [r for r in DENY if r not in deny]
deny.extend(added)
if added:
    changed.append(f"{len(added)} Read deny rule(s)")
if changed:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print("Usage defaults applied: " + ", ".join(changed))
else:
    print("usage defaults already present")
for n in notes:
    print("usage defaults: " + n)
PYEOF
