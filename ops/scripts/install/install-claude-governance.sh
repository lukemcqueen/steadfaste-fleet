#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  install-claude-governance.sh — Register the review MCP (server name "review")
#  servers at USER scope so Claude Code gets them in EVERY repo.
#
#  Problem (2026-09-29, Luke): the repo-root .mcp.json is PROJECT
#  scope — Claude Code loads it only in the steadfaste-fleet checkout.
#  In a separate repo Claude had NO loop-governance tools (no
#  begin_change / end_change), so governance silently didn't exist
#  there. Fix: register the same governance servers at USER scope
#  (~/.claude.json "mcpServers"), matching how core.hooksPath is
#  already global. The per-repo .mcp.json overrides for anyone who
#  wants a different set without touching the user defaults.
#
#  Usage:
#    bash install-claude-governance.sh            # add/update (idempotent)
#    bash install-claude-governance.sh --check    # show current registration
#    bash install-claude-governance.sh --remove   # remove our servers only
#
#  Supports macOS + Linux. Writes ~/.claude.json, preserving every
#  existing key (it backs up the file first). AGENT_NAME attributes cycles
#  to the host's agent: it is READ from the canonical
#  ~/.steadfaste-fleet/agent.env, with a generic `claude` fallback — never a
#  hardcoded name from another host (2026-12-04).
# ─────────────────────────────────────────────────────────────
set -euo pipefail

CLAUDE_JSON="${HOME}/.claude.json"
PYTHON="${PYTHON:-$(command -v python3)}"
# Resolve deployed MCP server paths (fleet-update.sh deploys here on both
# macOS and Linux). Fall back to the repo source when not deployed.
LOOP_GOV="${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py"
TASK_MCP="${HOME}/.steadfaste-fleet/scripts/task-mcp.py"
EXECUTOR_MCP="${HOME}/.steadfaste-fleet/scripts/executor-mcp.py"
BUS_MCP="${HOME}/.steadfaste-fleet/scripts/fleet-bus-mcp.py"
# Host identity comes from the canonical agent.env — never a hardcoded agent
# name from another host (2026-12-04). Generic fallback when the file is absent.
DEPLOY_DIR="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}"
if [[ -z "${AGENT_NAME:-}" && -f "$DEPLOY_DIR/agent.env" ]]; then
  AGENT_NAME="$(sed -n 's/^AGENT_NAME=//p' "$DEPLOY_DIR/agent.env" | head -1)"
fi
# agent.env is shell syntax (AGENT_NAME="moses"): the quotes and padding are
# not part of the name. Strip them as task-db.py's _env_agent_name() does — a
# literal '"moses"' baked into ~/.claude.json broke every tasks MCP call with
# role mycortex_reader_"moses" does not exist (2026-12-08).
_strip_ws() { local v="$1"; v="${v#"${v%%[![:space:]]*}"}"; printf '%s' "${v%"${v##*[![:space:]]}"}"; }
AGENT_NAME="$(_strip_ws "${AGENT_NAME:-}")"
AGENT_NAME="${AGENT_NAME#[\"\']}"; AGENT_NAME="${AGENT_NAME%[\"\']}"
AGENT_NAME="$(_strip_ws "$AGENT_NAME")"
AGENT_NAME="${AGENT_NAME:-claude}"
# Python that has the `mcp` package: prefer the cortex venv, fall back to PATH.
PY_CMD="${HOME}/.steadfaste-fleet/venv/bin/python3"
[[ -x "$PY_CMD" ]] || PY_CMD="${PYTHON}"

for f in "$LOOP_GOV" "$TASK_MCP" "$EXECUTOR_MCP" "$BUS_MCP"; do
  if [[ ! -f "$f" ]]; then
    echo "Warning: governance MCP server not found: $f"
    echo "  Run fleet-update.sh first, then this script."
  fi
done

MODE="add"
case "${1:-}" in
  --check|--list) MODE="check" ;;
  --remove) MODE="remove" ;;
esac

if [[ "$MODE" == "check" ]]; then
  echo "~/.claude.json:"
  if [[ -f "$CLAUDE_JSON" ]]; then
    "$PYTHON" -c "
import json,sys
d=json.load(open('$CLAUDE_JSON'))
for k,v in d.get('mcpServers',{}).items():
    print(f'  {k}: {v.get(\"command\",\"?\")} {\" \".join(v.get(\"args\",[]))} env={v.get(\"env\",{})}')
if not d.get('mcpServers'):
    print('  (no mcpServers registered)')
"
  else
    echo "  (no $CLAUDE_JSON)"
  fi
  exit 0
fi

# Back up existing config before touching it.
if [[ -f "$CLAUDE_JSON" ]]; then
  cp -p "$CLAUDE_JSON" "${CLAUDE_JSON}.bak.governance"
fi

"$PYTHON" - "$CLAUDE_JSON" "$LOOP_GOV" "$TASK_MCP" "$EXECUTOR_MCP" "$BUS_MCP" "$AGENT_NAME" "$MODE" "$PY_CMD" <<'PYEOF'
import json, os, sys

claude_json, loop_gov, task_mcp, executor_mcp, bus_mcp, agent_name, mode, py_cmd = sys.argv[1:]

# Merge our governance servers into the user-scope mcpServers map,
# preserving everything else the user already has.
def server(command, args, env=None):
    s = {"command": command, "args": list(args)}
    if env:
        s["env"] = env
    return s

GOVERNANCE = {
    # Slice B: the ONE loop-gov binary under BOTH role-distinct names, each with the
    # matching --role in its args (the doctor's role of record).
    # Use the ABSOLUTE paths passed in as argv (same vars the hermes config uses);
    # never a literal ~ — Claude Code / posix_spawn does not shell-expand it, so a
    # tilde-prefixed command or arg ENOENTs (see docs/design/claude-governance.md).
    "loop-governance": server(py_cmd,
                              [loop_gov, "--role", "loop-governance"],
                              {"AGENT_NAME": "{{AGENT_NAME}}"}),
    "review": server(py_cmd,
                              [loop_gov, "--role", "review"],
                              {"AGENT_NAME": "{{AGENT_NAME}}"}),
    "tasks": server(py_cmd,
                    [task_mcp],
                    {"AGENT_NAME": "{{AGENT_NAME}}"}),
    "executor": server(py_cmd,
                       [executor_mcp],
                       {"AGENT_NAME": "{{AGENT_NAME}}"}),
    "agent-bus": server(py_cmd,
                        [bus_mcp],
                        {"AGENT_NAME": "{{AGENT_NAME}}"}),
}

# Replace the placeholder with the real agent name.
for name in GOVERNANCE:
    GOVERNANCE[name]["env"]["AGENT_NAME"] = agent_name

data = {}
if os.path.exists(claude_json):
    with open(claude_json) as f:
        data = json.load(f)
if not isinstance(data, dict):
    data = {}

servers = data.setdefault("mcpServers", {})
# Slice B: both role-distinct names (loop-governance + review) are upserted below;
# the old one-name dedupe that DELETED a loop-governance entry is gone — that name is
# now a real, role-distinct registration the doctor requires.
if mode == "remove":
    removed = [n for n in GOVERNANCE if n in servers]
    for n in removed:
        del servers[n]
    print("Removed governance servers:", ", ".join(removed) if removed else "(none present)")
else:
    prior = set(servers) & set(GOVERNANCE)
    servers.update(GOVERNANCE)
    data["mcpServers"] = servers
    added = [n for n in GOVERNANCE if n not in prior]
    print("Registered governance servers (user scope):", ", ".join(GOVERNANCE))
    if added:
        print("  newly added:", ", ".join(added))
    else:
        print("  (all already present — updated in place)")

with open(claude_json, "w") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
print(f"Wrote {claude_json}")
PYEOF
CLAUDE_SETTINGS="${HOME}/.claude/settings.json"
# Headless approvals (2026-12-04): the committed project-scope .mcp.json is NOT
# approved automatically — without these two settings every governance tool sits
# at "Pending approval" and an unattended Claude Code run (gateway, cron, -p)
# cannot call begin_change/end_change at all. Merge, never overwrite: other keys
# and other servers are preserved.
if [[ "$MODE" == "add" ]]; then
  [[ -f "$CLAUDE_SETTINGS" ]] && cp -p "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.mcp-approvals"
  "$PY_CMD" - "$CLAUDE_SETTINGS" loop-governance review tasks executor agent-bus <<'PYEOF'
import json, os, sys
path, names = sys.argv[1], sys.argv[2:]
data = {}
if os.path.exists(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        data = {}
if not isinstance(data, dict):
    data = {}
enabled = data.setdefault("enabledMcpjsonServers", [])
for n in names:
    if n not in enabled:
        enabled.append(n)
perms = data.setdefault("permissions", {})
if not isinstance(perms, dict):
    perms = data["permissions"] = {}
allow = perms.setdefault("allow", [])
for n in names:
    rule = "mcp__" + n
    if rule not in allow:
        allow.append(rule)
os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
with open(path, "w") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
print("Approved MCP servers for unattended use:", ", ".join(names))
PYEOF
fi

# ─────────────────────────────────────────────────────────────
#  Repair step (2026-12-04, moses): a repo-root .mcp.json may hardcode ANOTHER
#  host's absolute paths (a macOS /Users/... tree on Linux). Claude Code feeds
#  command/args to posix_spawn and interpolates NOTHING (measured 2026-12-04,
#  cycle #8803: docs/evidence/mcp-no-interpolation-2026-12-04.txt; same
#  failure mode as commit 61a01a4ff, which unexpanded ~ after MCP servers
#  ENOENTed at startup), so
#  those servers ENOENT
#  at spawn — and because project scope shadows user scope for same-named
#  servers, they silently replace the correct user-scope registrations we just
#  wrote (the Claude bot lost begin_change/end_change exactly this way).
#  If any .mcp.json server under the fleet checkout references an absolute path
#  that does not EXIST on this host, disable that project's file via
#  disabledMcpjsonServers in ~/.claude.json so the good user-scope servers are
#  used. Idempotent; a host whose file resolves locally gets no disable entries.
#  A malformed/unreadable repo file FAILS the install (exit 1, message on
#  stderr): user scope was still registered, but the broken file can keep
#  shadowing it, so the operator must fix or remove the file — never silent.
#  MCP_REPO_ROOT overridable so tests can point at a temp checkout.
REPO_ROOT="${MCP_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
REPO_MCP="$REPO_ROOT/.mcp.json"
if [[ "$MODE" == "add" && -f "$REPO_MCP" ]]; then
  "$PYTHON" - "$CLAUDE_JSON" "$REPO_MCP" "$REPO_ROOT" <<'PYEOF2'
import json, os, sys
claude_json, repo_mcp, repo_root = sys.argv[1:]

def local_path(tok: str) -> bool:
    # Absolute token must resolve to something that EXISTS on this host
    # (checks the FULL path, not just the top-level dir). Anything that is not
    # an absolute path (python3, uvx, --role, bare names) resolves via PATH or
    # is not a path at all and is treated as local.
    return (not tok.startswith("/")) or os.path.exists(tok)

try:
    doc = json.load(open(repo_mcp))
except (OSError, ValueError) as exc:
    # Broken repo file keeps shadowing the good user-scope servers, so the
    # operator must fix or remove it — signal failure (exit 1), never silent.
    print("mcp repair: ERROR " + repo_mcp + " unreadable or not valid JSON ("
          + str(exc) + ") - user scope was registered but the broken project "
          "file can still shadow it; fix or remove the file, then re-run",
          file=sys.stderr)
    sys.exit(1)
missing = []
for name, cfg in (doc.get("mcpServers") or {}).items():
    cfg = cfg or {}
    toks = [cfg.get("command", "")] + list(cfg.get("args") or [])
    if any(tok and not local_path(tok) for tok in toks):
        missing.append(name)
if not missing:
    print("mcp repair: repo .mcp.json paths all resolve on this host - nothing disabled")
    sys.exit(0)

data = {}
if os.path.exists(claude_json):
    with open(claude_json) as f:
        data = json.load(f)
if not isinstance(data, dict):
    data = {}
projects = data.setdefault("projects", {})
entry = projects.setdefault(repo_root, {})
disabled = set(entry.get("disabledMcpjsonServers") or [])
disabled.update(missing)
entry["disabledMcpjsonServers"] = sorted(disabled)
entry["enabledMcpjsonServers"] = entry.get("enabledMcpjsonServers") or []
with open(claude_json, "w") as f:
    json.dump(data, f, indent=2)
print("mcp repair: disabled missing-path .mcp.json servers for " + repo_root + ": "
      + ", ".join(sorted(missing)))
PYEOF2
fi

# Skill-load hook (2026-12-03): Claude Code has no skill_view, so the reflexion
# gate saw no skill load until the harness recorded its SKILL.md reads. Merge
# the PostToolUse/Read hook into ~/.claude/settings.json (idempotent, other
# hooks kept). Removal is a manual settings edit: --remove leaves it alone.
SKILL_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/skill-load-hook.py"
if [[ "$MODE" == "add" && -f "$SKILL_HOOK" ]]; then
  [[ -f "$CLAUDE_SETTINGS" ]] && cp -p "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
  "$PY_CMD" "$SKILL_HOOK" --install "$CLAUDE_SETTINGS" "$PY_CMD $SKILL_HOOK"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $SKILL_HOOK not deployed — run fleet-update.sh, then this script."
fi
# No-verify hook (cycle 11598): Claude Code has no Hermes enforcer, so a PreToolUse/Bash hook
# refuses typed git hook skips (--no-verify, commit -n, hooksPath/GIT_CONFIG_*/HOME overrides,
# hook-free plumbing) with the shared detector. Idempotent; other hooks kept. The detector and
# this hook both fail closed when missing or broken.
NO_VERIFY_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/no-verify-hook.py"
if [[ "$MODE" == "add" && -f "$NO_VERIFY_HOOK" ]]; then
  [[ -f "$CLAUDE_SETTINGS" ]] && cp -p "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
  # `|| exit 2`: Claude Code treats exit 2 as a block and any other non-zero exit as a
  # NON-blocking error, so a syntax error, an import failure or a missing interpreter in the
  # hook would let the command run. The shim maps every failure to 2 (ADV-11598-62).
  # Paths are shell-quoted: Claude Code runs the command through a shell (ADV-11598-70).
  NV_CMD="$(printf '%q %q' "$PY_CMD" "$NO_VERIFY_HOOK") || exit 2"
  "$PY_CMD" "$NO_VERIFY_HOOK" --install "$CLAUDE_SETTINGS" "$NV_CMD"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $NO_VERIFY_HOOK not deployed — run fleet-update.sh, then this script."
fi
# Usage defaults (operator decision 2026-12-09, task_event #472): fleet Claude agents
# default to model "opusplan" (Opus plans, Sonnet executes), compact sooner
# (CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000), and never Read bulky generated files.
# Merge only: an explicit user model wins, a smaller compact window wins, existing
# deny rules and every other key are kept. CLAUDE_CODE_MAX_CONTEXT_TOKENS is a
# model-window override for custom endpoints and is never touched. Removal is a manual
# settings edit: --remove leaves it alone (like the skill hook).
if [[ "$MODE" == "add" ]]; then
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
fi
echo "Done. Restart the Claude Code session to load the new servers."
echo "Verify: bash $(cd "$(dirname "$0")" && pwd)/install-claude-governance.sh --check"