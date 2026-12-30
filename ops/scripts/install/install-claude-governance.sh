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
#    bash install-claude-governance.sh --remove   # remove our servers + hooks only
#
#  --remove (plan X2): the fleet servers in ~/.claude.json (mcp_surface_all_names)
#  AND the fleet entries in ~/.claude/settings.json — our hooks (matched by
#  basename under the fleet hook dirs) and our MCP approvals — backup first, the
#  user's own entries untouched. Absent files → exit 0. Unknown option → exit 2.
#  Idempotent: a second add run leaves both files byte-identical.
#
#  Supports macOS + Linux. Writes ~/.claude.json, preserving every
#  existing key (it backs up the file first). AGENT_NAME attributes cycles
#  to the host's agent: it is READ from the canonical
#  ~/.steadfaste-fleet/agent.env, with a generic `claude` fallback — never a
#  hardcoded name from another host (2026-12-04).
# ─────────────────────────────────────────────────────────────
set -euo pipefail

_GOV_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${_GOV_HERE}/mcp-surface.inc.sh"

usage() { echo "Usage: $(basename "$0") [--check|--remove]"; }
MODE="add"
case "${1:-}" in
  "") ;;
  --check|--list) MODE="check" ;;
  --remove) MODE="remove" ;;
  --help|-h) sed -n '2,30p' "$0"; exit 0 ;;
  *) echo "install-claude-governance: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "install-claude-governance: unexpected argument: $2" >&2; usage >&2; exit 2
fi

CLAUDE_JSON="${HOME}/.claude.json"
CLAUDE_SETTINGS="${HOME}/.claude/settings.json"
if [[ "$MODE" == "remove" ]]; then
  # File entries only (no CLI step: this installer writes the files itself).
  mcp_remove_file_entries mcpServers "$CLAUDE_JSON" || exit 1
  mcp_remove_file_entries claude-settings "$CLAUDE_SETTINGS" || exit 1
  echo "Done. Restart the Claude Code session to drop the removed servers and hooks."
  exit 0
fi
# resolve_python comes from mcp-surface.inc.sh, sourced at the top of this script.
PYTHON="$(resolve_python || true)"
if [[ -z "$PYTHON" ]]; then
  echo "claude governance: COULD NOT APPLY — no python3 found (PATH, /opt/homebrew/bin, /usr/local/bin, /usr/bin)" >&2
  exit 3
fi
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

MODE="add"
case "${1:-}" in
  --check|--list) MODE="check" ;;
  --remove) MODE="remove" ;;
esac
# Presence gate (operator 2026-12-09): Claude governance runs IF Claude Code is installed.
# claude_code_present() is the one rule every Claude installer and the doctor share; it
# holds under fleet-update's minimal launchd/systemd/cron PATH. --check/--remove are
# never gated.
if [[ "$MODE" == "add" ]] && ! claude_code_present; then
  echo "claude governance: Claude Code is not installed on this host — nothing to do"
  exit 0
fi

for f in "$LOOP_GOV" "$TASK_MCP" "$EXECUTOR_MCP" "$BUS_MCP"; do
  if [[ ! -f "$f" ]]; then
    echo "Warning: governance MCP server not found: $f"
    echo "  Run fleet-update.sh first, then this script."
  fi
done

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
  # The fleet hooks, by the same basename list --remove uses.
  echo "~/.claude/settings.json hooks:"
  # shellcheck disable=SC2046  # basenames: no spaces, one argument each
  "$PYTHON" -c '
import json, os, sys
path, names = sys.argv[1], sys.argv[2:]
data = json.load(open(path)) if os.path.exists(path) else {}
commands = [str(h.get("command", "")) for entries in (data.get("hooks") or {}).values()
            for e in entries for h in e.get("hooks", [])]
for n in names:
    print("  " + n + ": " + next((c for c in commands if n in c), "NOT registered"))
' "$CLAUDE_SETTINGS" $(mcp_surface_hook_basenames)
  exit 0
fi

# Back up existing config before touching it — kept only when the run CHANGES the
# file, so a re-run that changes nothing writes nothing (plan I5: `fleet install`
# twice is a no-op).
_gov_snap() { [[ -f "$1" ]] && cp -p "$1" "$1.gov-snap.$$" || true; }
_gov_keep_bak() {
  local f="$1" bak="$2" snap="$1.gov-snap.$$"
  [[ -f "$snap" ]] || return 0
  if [[ -f "$f" ]] && cmp -s "$snap" "$f"; then rm -f "$snap"; else mv -f "$snap" "$bak"; fi
}
# A run that dies mid-way leaves no snapshot behind.
trap 'rm -f "${CLAUDE_JSON}.gov-snap.$$" "${CLAUDE_SETTINGS}.gov-snap.$$"' EXIT
_gov_snap "$CLAUDE_JSON"

# The committed project-scope .mcp.json is the CANONICAL server text (portable
# wrapper: runtime AGENT_NAME from agent.env, $HOME paths). User scope reuses it
# verbatim so the doctor's "Claude MCP servers" check (one definition per name)
# stays quiet; MCP_REPO_ROOT is overridable for tests, same as the repair step.
# fleet-update runs the DEPLOYED copy of this script, which is outside the clone, so
# the clone comes from the shared helper and never from this file's own location.
REPO_ROOT="${MCP_REPO_ROOT:-$(mcp_surface_repo_root)}"
REPO_MCP="$REPO_ROOT/.mcp.json"
if [[ "$MODE" == "add" && ! -f "$REPO_MCP" ]]; then
  echo "  NOTE: no steadfaste-fleet .mcp.json found (clone: ${REPO_ROOT:-not found}) — registering direct commands instead" >&2
fi

"$PYTHON" - "$CLAUDE_JSON" "$LOOP_GOV" "$TASK_MCP" "$EXECUTOR_MCP" "$BUS_MCP" "$AGENT_NAME" "$MODE" "$PY_CMD" "$REPO_MCP" <<'PYEOF'
import json, os, re, sys

claude_json, loop_gov, task_mcp, executor_mcp, bus_mcp, agent_name, mode, py_cmd, repo_mcp = sys.argv[1:]

# Merge our governance servers into the user-scope mcpServers map,
# preserving everything else the user already has.
def server(command, args, env=None):
    s = {"command": command, "args": list(args)}
    if env:
        s["env"] = env
    return s

# Slice B: the ONE loop-gov binary under BOTH role-distinct names, each with the
# matching --role in its args (the doctor's role of record). The DIRECT form uses
# the ABSOLUTE paths passed in as argv (same vars the hermes config uses);
# never a literal ~ — Claude Code / posix_spawn does not shell-expand it, so a
# tilde-prefixed command or arg ENOENTs (see docs/design/claude-governance.md).
DIRECT = {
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

# Prefer the committed .mcp.json command/args for each name (2026-12-10): both
# scopes then carry ONE identical definition and the doctor's clash check
# passes. Skip a project entry whose paths do not resolve on THIS host — a
# foreign-path file (another host's home) must not leak into user scope; the
# repair step below disables that project server, and the DIRECT form stays.
_FOREIGN = re.compile(r"/(?:[\w-]*home|Users|root)/[^\"'\s:;,=]+")

def _local(tok: str) -> bool:
    # Bare absolute token must resolve locally. Anything else (python3, uvx,
    # --role, bare names) resolves via PATH or is not a path at all.
    if tok.startswith("/"):
        return os.path.exists(tok)
    # Wrapper text (the -c body): the canonical wrapper is $HOME-portable, so a
    # LITERAL absolute home path inside it is another host's path unless it
    # exists here (2026-12-10, ADV-15583-1). Matches any segment ending in
    # "home" (incl. the synthetic /nonexistent-home used in tests), macOS
    # /Users, and /root — never $HOME (uppercase, $-prefixed).
    return all(os.path.exists(m.group(0)) for m in _FOREIGN.finditer(tok))

GOVERNANCE = dict(DIRECT)
try:
    with open(repo_mcp) as _f:
        _doc = json.load(_f)
except (OSError, ValueError):
    _doc = None
# ADV-15583-2: valid JSON in the WRONG SHAPE (top-level list, mcpServers as a
# list) must not crash the merge — only a dict-of-dicts carries server specs;
# anything else falls back to DIRECT just like an unreadable file.
_proj = {}
if isinstance(_doc, dict):
    _m = _doc.get("mcpServers")
    if isinstance(_m, dict):
        _proj = _m
for _name in DIRECT:
    _spec = _proj.get(_name)
    if not isinstance(_spec, dict):
        continue
    # ADV-15583-1: an entry with NO spawnable command (url/sse-style, a typo,
    # null) must not overwrite the DIRECT form with an empty-command server —
    # keep the fallback like every other unusable shape.
    _cmd = _spec.get("command")
    if not isinstance(_cmd, str) or not _cmd.strip():
        continue
    # ADV-15592-1: `args` must be a list of strings — a non-string element
    # (a number, a dict, a bare scalar) would crash _local() at .startswith,
    # and a dict/string is the wrong shape for posix_spawn anyway. Treat it
    # like every other unusable shape: keep the DIRECT fallback. An ABSENT
    # args is the NORMAL shape for a command-only stdio server — copy it
    # with empty args (ADV-15596-1).
    _args = _spec.get("args")
    if _args is None:
        _args = []
    if not isinstance(_args, list) or not all(
            isinstance(_a, str) for _a in _args):
        continue
    _toks = [_cmd] + _args
    if any(_t and not _local(_t) for _t in _toks):
        continue
    GOVERNANCE[_name] = server(_cmd,
                               _args,
                               {"AGENT_NAME": "{{AGENT_NAME}}"})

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
_gov_keep_bak "$CLAUDE_JSON" "${CLAUDE_JSON}.bak.governance"
# Headless approvals (2026-12-04): the committed project-scope .mcp.json is NOT
# approved automatically — without these two settings every governance tool sits
# at "Pending approval" and an unattended Claude Code run (gateway, cron, -p)
# cannot call begin_change/end_change at all. Merge, never overwrite: other keys
# and other servers are preserved.
if [[ "$MODE" == "add" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  # Through ops/scripts/lib/claude_settings.py: an unusable settings.json is left untouched
  # and reported (it used to be treated as {} and overwritten), writes are atomic, and
  # settings.json.bak.mcp-approvals is taken only when something changes (cycle 12108).
  _cs_lib="$(claude_settings_lib_dir || true)"
  if [[ -z "$_cs_lib" ]]; then
    echo "claude governance: COULD NOT APPLY MCP approvals — claude_settings.py not found (run fleet update)" >&2
    exit 3
  fi
  "$PYTHON" - "$_cs_lib" "$CLAUDE_SETTINGS" loop-governance review tasks executor agent-bus <<'PYEOF'
import sys

sys.path.insert(0, sys.argv[1])
import claude_settings as cs  # noqa: E402

path, names = sys.argv[2], sys.argv[3:]
try:
    data = cs.load(path)
    enabled = cs.child_list(data, "enabledMcpjsonServers", path)
    allow = cs.child_list(cs.child(data, "permissions", path), "allow", path + " permissions")
    for n in names:
        if n not in enabled:
            enabled.append(n)
        if "mcp__" + n not in allow:
            allow.append("mcp__" + n)
    cs.save(path, data, "mcp-approvals")
except cs.SettingsError as exc:
    print(f"claude governance: COULD NOT APPLY MCP approvals — {exc}", file=sys.stderr)
    sys.exit(3)
print("Approved MCP servers for unattended use:", ", ".join(names))
PYEOF
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.mcp-approvals"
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
if [[ "$MODE" == "add" && -f "$REPO_MCP" ]]; then
  "$PYTHON" - "$CLAUDE_JSON" "$REPO_MCP" "$REPO_ROOT" <<'PYEOF2'
import json, os, re, sys
claude_json, repo_mcp, repo_root = sys.argv[1:]

# Same foreign-path rule as the copy step: a bare absolute token must resolve
# locally, and wrapper text (-c body) must not carry a LITERAL absolute home
# path that is absent here (canonical wrapper is $HOME-portable). Anything else
# (python3, uvx, --role, bare names) resolves via PATH or is not a path.
_FOREIGN = re.compile(r"/(?:[\w-]*home|Users|root)/[^\"'\s:;,=]+")

def local_path(tok: str) -> bool:
    if tok.startswith("/"):
        return os.path.exists(tok)
    return all(os.path.exists(m.group(0)) for m in _FOREIGN.finditer(tok))

try:
    doc = json.load(open(repo_mcp))
    # ADV-15583-2: valid JSON in the wrong shape is as untrustworthy as
    # unparseable JSON — a top-level list or a non-object mcpServers cannot be
    # enumerated, so fail closed with the same loud ERROR as the malformed case.
    if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict):
        raise ValueError("mcpServers must be an object")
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
    # ADV-15596-1: a truthy non-dict entry (a string, a list) cannot be a
    # server spec — .get would crash. Fail closed: disable it.
    if not isinstance(cfg, dict):
        missing.append(name)
        continue
    # ADV-15596-1 (command shape): a PRESENT non-string `command` (a list
    # or a number) would crash local_path() at .startswith. Fail closed:
    # disable it. An ABSENT command is the normal shape for a url/sse
    # server — `command` contributes the empty token and is skipped, so
    # only the args are checked for that kind (and only when present).
    _cmd = cfg.get("command")
    if _cmd is not None and not isinstance(_cmd, str):
        missing.append(name)
        continue
    # ADV-15592-1: a PRESENT but wrong-shape `args` (non-list, non-string
    # element) is unverifiable — local_path() would crash on a number's
    # .startswith, and a wrong-shape args cannot be trusted to spawn. Fail
    # closed: disable the server like any missing-path entry, never leave it
    # shadowing user scope. An ABSENT args is the NORMAL shape for a
    # command-only stdio server and a url/sse server — never disable those
    # (ADV-15596-1).
    _args = cfg.get("args")
    if _args is None:
        _args = []
    if not isinstance(_args, list) or not all(
            isinstance(_a, str) for _a in _args):
        missing.append(name)
        continue
    toks = ([_cmd] if isinstance(_cmd, str) else []) + _args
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
# hooks kept). --remove takes it out again (mcp_remove_file_entries).
SKILL_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/skill-load-hook.py"
if [[ "$MODE" == "add" && -f "$SKILL_HOOK" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  "$PY_CMD" "$SKILL_HOOK" --install "$CLAUDE_SETTINGS" "$PY_CMD $SKILL_HOOK"
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $SKILL_HOOK not deployed — run fleet-update.sh, then this script."
fi
# No-verify hook (cycle 11598): Claude Code has no Hermes enforcer, so a PreToolUse/Bash hook
# refuses typed git hook skips (--no-verify, commit -n, hooksPath/GIT_CONFIG_*/HOME overrides,
# hook-free plumbing) with the shared detector. Idempotent; other hooks kept. The detector and
# this hook both fail closed when missing or broken.
NO_VERIFY_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/no-verify-hook.py"
if [[ "$MODE" == "add" && -f "$NO_VERIFY_HOOK" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  # `|| exit 2`: Claude Code treats exit 2 as a block and any other non-zero exit as a
  # NON-blocking error, so a syntax error, an import failure or a missing interpreter in the
  # hook would let the command run. The shim maps every failure to 2 (ADV-11598-62).
  # Paths are shell-quoted: Claude Code runs the command through a shell (ADV-11598-70).
  NV_CMD="$(printf '%q %q' "$PY_CMD" "$NO_VERIFY_HOOK") || exit 2"
  "$PY_CMD" "$NO_VERIFY_HOOK" --install "$CLAUDE_SETTINGS" "$NV_CMD"
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $NO_VERIFY_HOOK not deployed — run fleet-update.sh, then this script."
fi
# Session-store hook (operator 2026-12-17): keeps an agent in its own project's memory and
# transcripts; another project's store needs an operator grant. Same `|| exit 2` shim and
# quoting as the no-verify hook above; the shared policy is scripts/lib/session-store-guard.py.
SESSION_STORE_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/session-store-hook.py"
if [[ "$MODE" == "add" && -f "$SESSION_STORE_HOOK" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  SS_CMD="$(printf '%q %q' "$PY_CMD" "$SESSION_STORE_HOOK") || exit 2"
  "$PY_CMD" "$SESSION_STORE_HOOK" --install "$CLAUDE_SETTINGS" "$SS_CMD"
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $SESSION_STORE_HOOK not deployed — run fleet-update.sh, then this script."
fi
# Write gate (cycle 16930): no native write in a repo without a live governance lock, refused at
# the tool call instead of at commit. Same `|| exit 2` shim and quoting; the decision is
# scripts/lib/write-gate.py. BOTH files must be deployed: the hook fails closed, so registering
# it without its gate would block every write and Bash call in every Claude session.
WRITE_GATE_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/write-gate-hook.py"
WRITE_GATE_CORE="${HOME}/.steadfaste-fleet/scripts/lib/write-gate.py"
if [[ "$MODE" == "add" && -f "$WRITE_GATE_HOOK" && -f "$WRITE_GATE_CORE" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  WG_CMD="$(printf '%q %q' "$PY_CMD" "$WRITE_GATE_HOOK") || exit 2"
  "$PY_CMD" "$WRITE_GATE_HOOK" --install "$CLAUDE_SETTINGS" "$WG_CMD"
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $WRITE_GATE_HOOK or $WRITE_GATE_CORE not deployed — run fleet-update.sh, then this script."
fi
# Candor hook (cycle 18435): a Stop hook, and a style check, so it fails open. The file test is part of
# that: python exits 2 when its script is gone, and Claude Code reads 2 from a Stop hook as a block.
CANDOR_HOOK="${HOME}/.steadfaste-fleet/harnesses/claude-code/candor-hook.py"
if [[ "$MODE" == "add" && -f "$CANDOR_HOOK" ]]; then
  _gov_snap "$CLAUDE_SETTINGS"
  "$PY_CMD" "$CANDOR_HOOK" --install "$CLAUDE_SETTINGS" "$(printf 'test ! -f %q || %q %q' "$CANDOR_HOOK" "$PY_CMD" "$CANDOR_HOOK")"
  _gov_keep_bak "$CLAUDE_SETTINGS" "${CLAUDE_SETTINGS}.bak.governance"
elif [[ "$MODE" == "add" ]]; then
  echo "Warning: $CANDOR_HOOK not deployed — run fleet-update.sh, then this script."
fi
# Usage defaults (operator 2026-12-09, task_event #472) live in their own installer,
# which sits beside this one in the repo and when deployed; fleet-update runs THIS script
# on every update, so this call is how every Claude host gets them. A failure is this
# script's failure (exit 3 at the end), so fleet-update's loop reports it, never a
# silent success. --remove leaves the defaults alone.
_usage_rc=0
if [[ "$MODE" == "add" ]]; then
  if [[ -f "${_GOV_HERE}/install-claude-usage-defaults.sh" ]]; then
    PYTHON="$PYTHON" bash "${_GOV_HERE}/install-claude-usage-defaults.sh" || _usage_rc=$?
  else
    echo "claude governance: COULD NOT APPLY usage defaults — ${_GOV_HERE}/install-claude-usage-defaults.sh is missing (run fleet update)" >&2
    _usage_rc=3
  fi
fi
echo "Done. Restart the Claude Code session to load the new servers."
echo "Verify: bash $(cd "$(dirname "$0")" && pwd)/install-claude-governance.sh --check"
if [[ "$_usage_rc" -ne 0 ]]; then
  echo "claude governance: usage defaults NOT applied (rc=${_usage_rc}) — see the message above" >&2
  exit 3
fi
