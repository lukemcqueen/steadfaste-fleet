#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  test_claude_governance_installer.sh — regression test for
#  ops/scripts/install/install-claude-governance.sh
#
#  Proves (2026-09-29, governance-agnostic-claude):
#    1. Registers the 5 governance MCP servers at USER scope (loop-governance,
#       review, tasks, executor, agent-bus).
#    2. Preserves every pre-existing ~/.claude.json key (never clobbers).
#    3. Preserves the user's own non-governance mcpServers.
#    4. Is idempotent (second run = same server set).
#    5. --remove strips only the governance servers.
#    6. No rendered command/arg carries a literal `~` (Claude Code / posix_spawn
#       does not shell-expand it — see docs/design/claude-governance.md §6.2).
#    7. Runs against a temp HOME — never touches the real ~/.claude.json.
#
#  Run:  bash tests/test_claude_governance_installer.sh
# ─────────────────────────────────────────────────────────────
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$REPO/ops/scripts/install/install-claude-governance.sh"
FAILS=0

check() { # check <name> <0|1>
  if [[ "$2" == "1" ]]; then echo "  PASS  $1"; else echo "  FAIL  $1"; FAILS=$((FAILS+1)); fi
}

TD="$(mktemp -d)"
trap 'rm -rf "$TD"' EXIT
HOME_T="$TD/home"; mkdir -p "$HOME_T"
CJ="$HOME_T/.claude.json"

# A pre-existing config with user state + a user-owned server.
cat > "$CJ" <<'EOF'
{
  "firstStartTime": "2026-08-30T07:49:17.307Z",
  "machineID": "abc123",
  "migrationVersion": 13,
  "mcpServers": {"user-own-server": {"command": "uvx", "args": ["x"]}}
}
EOF

export HOME="$HOME_T" PYTHON="$(command -v python3)"
unset AGENT_NAME 2>/dev/null || true

# Claude Code installed the way the native installer lays it out, so every case below runs
# on a real "Claude host" whatever this machine's PATH holds (the presence rule itself is
# covered in test_claude_usage_defaults_enforced.py and test_claude_presence_rule.py). Later
# cases delete ~/.claude.json to model a fresh install; the CLI keeps the host a Claude host.
mkdir -p "$HOME_T/.local/bin"
printf '#!/bin/sh\nexit 0\n' > "$HOME_T/.local/bin/claude"
chmod 755 "$HOME_T/.local/bin/claude"

# The canonical host identity lives in ~/.steadfaste-fleet/agent.env. The
# installer must READ it — never hardcode one host's agent name (2026-12-04).
mkdir -p "$HOME_T/.steadfaste-fleet"
cat > "$HOME_T/.steadfaste-fleet/agent.env" <<'EOF'
AGENT_NAME=testagent
EOF

bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["machineID"] == "abc123", "existing key lost"
assert d["mcpServers"]["user-own-server"]["command"] == "uvx", "user server clobbered"
for n in ("loop-governance", "review", "tasks", "executor", "agent-bus"):
    assert n in d["mcpServers"], f"{n} missing"
assert d["mcpServers"]["review"]["env"]["AGENT_NAME"] == "testagent", (
    "AGENT_NAME not read from agent.env: " + d["mcpServers"]["review"]["env"]["AGENT_NAME"])
assert d["mcpServers"]["loop-governance"]["env"]["AGENT_NAME"] == "testagent"
EOF
check "run1: user keys preserved + 5 governance servers + AGENT_NAME from agent.env" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# No agent.env on the host → a GENERIC default, never another host's agent name.
rm -f "$HOME_T/.steadfaste-fleet/agent.env"
bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
name = d["mcpServers"]["review"]["env"]["AGENT_NAME"]
assert name == "claude", f"generic fallback expected, got {name!r}"
assert name != "titusclaude", "another host's agent name must never be the default"
EOF
check "run1b: no agent.env -> generic AGENT_NAME=claude (never a host literal)" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# agent.env written shell-style with quotes (the live host format since
# 2026-11-13). The quotes are syntax, not part of the name: a literal
# '"moses"' reached task-db as role mycortex_reader_"moses" (2026-12-08).
for quoted in 'AGENT_NAME="testagent"' "AGENT_NAME='testagent'" 'AGENT_NAME=" testagent "'; do
  printf '%s\n' "$quoted" > "$HOME_T/.steadfaste-fleet/agent.env"
  bash "$SCRIPT" >/dev/null 2>&1
  python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
for n in ("loop-governance", "review", "tasks", "executor", "agent-bus"):
    name = d["mcpServers"][n]["env"]["AGENT_NAME"]
    assert name == "testagent", f"{n}: quotes/space must be stripped, got {name!r}"
EOF
  check "run1q: quoted agent.env ($quoted) -> AGENT_NAME=testagent" "$([ $? -eq 0 ] && echo 1 || echo 0)"
done

# Restore the identity file for the remaining runs.
cat > "$HOME_T/.steadfaste-fleet/agent.env" <<'EOF'
AGENT_NAME=testagent
EOF

# Headless approvals: the installer must MERGE settings.json, never overwrite it,
# or a project-scope .mcp.json leaves every governance tool at "Pending approval".
mkdir -p "$HOME_T/.claude"
cat > "$HOME_T/.claude/settings.json" <<'EOF'
{"theme":"light","permissions":{"allow":["Bash(ls)"]}}
EOF
bash "$SCRIPT" >/dev/null 2>&1
python3 - "$HOME_T/.claude/settings.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["theme"] == "light", "existing settings clobbered"
assert "Bash(ls)" in d["permissions"]["allow"], "existing allow rule clobbered"
for n in ("loop-governance", "review", "tasks", "executor", "agent-bus"):
    assert n in d["enabledMcpjsonServers"], f"{n} not approved"
    assert f"mcp__{n}" in d["permissions"]["allow"], f"{n} tool not allowed"
EOF
check "run1c: headless MCP approvals merged, existing settings preserved" "$([ $? -eq 0 ] && echo 1 || echo 0)"

bash "$SCRIPT" >/dev/null 2>&1
python3 - "$HOME_T/.claude/settings.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["enabledMcpjsonServers"].count("review") == 1, "duplicate approval"
assert d["permissions"]["allow"].count("mcp__review") == 1, "duplicate allow rule"
EOF
check "run1d: approvals idempotent (no duplicates)" "$([ $? -eq 0 ] && echo 1 || echo 0)"

BEFORE="$(python3 -c "import json;print(sorted(json.load(open('$CJ'))['mcpServers']))")"
bash "$SCRIPT" >/dev/null 2>&1
AFTER="$(python3 -c "import json;print(sorted(json.load(open('$CJ'))['mcpServers']))")"
check "run2: idempotent (same server set)" "$([ "$BEFORE" = "$AFTER" ] && echo 1 || echo 0)"

bash "$SCRIPT" --check >/dev/null 2>&1; RC=$?
check "--check exits 0" "$([ $RC -eq 0 ] && echo 1 || echo 0)"

bash "$SCRIPT" --remove >/dev/null 2>&1
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert "user-own-server" in d["mcpServers"], "remove took the user's server"
assert "review" not in d["mcpServers"], "governance server survived remove"
EOF
check "--remove strips governance only, keeps user's own" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 6. A PRE-Slice-B config carries a single "loop-governance" entry pointing at the probe
#    WITHOUT a --role (the old one-name shape). An idempotent reinstall must upsert the
#    current Slice-B shape: BOTH loop-governance (--role loop-governance) AND review
#    (--role review) exist — no missing role, no duplicated probe under a third name.
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
# Rebuild a bare/legacy entry (no role) to overwrite after the earlier --remove.
d["mcpServers"]["loop-governance"] = {
    "command": "python3",
    "args": ["loop-gov-mcp.py"],
}
json.dump(d, open(sys.argv[1], "w"))
EOF
grep -q '"loop-governance"' "$CJ" || { echo "  FAIL  6a: legacy seed itself did not land"; FAILS=$((FAILS+1)); }
bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
# Both role-distinct loop-gov registrations present, each role-matched. The
# rendered form is either the DIRECT one (["<py>", "<loop-gov>", "--role", "<r>"])
# or the .mcp.json wrapper (["-c", "<wrapper text carrying --role <r>>"]) — both
# must carry their OWN role and never the sibling's.
def rendered(entry):
    return entry["command"] + " " + " ".join(entry["args"])
lg = rendered(d["mcpServers"]["loop-governance"])
rv = rendered(d["mcpServers"]["review"])
assert "--role loop-governance" in lg, "lifecycle role missing: " + lg
assert "--role review" in rv, "review role missing: " + rv
assert "--role review" not in lg, "cross-role leak into loop-governance"
assert "--role loop-governance" not in rv, "cross-role leak into review"
print("single probe under both role-matched names")
EOF
check "6a: legacy entry replaces with loop-governance + review, role-matched" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 6b. The doctor's "Claude MCP servers" check warns when the same name is defined
# in user AND project scope with DIFFERENT commands. User scope must carry the
# committed .mcp.json command/args VERBATIM (2026-12-10) so the normalized
# strings match and the check stays quiet.
python3 - "$CJ" "$REPO/.mcp.json" <<'EOF'
import json, sys
cj, mcp = sys.argv[1:]
user = json.load(open(cj))["mcpServers"]
proj = (json.load(open(mcp)) or {}).get("mcpServers") or {}
for n in ("loop-governance", "review", "tasks", "executor", "agent-bus"):
    u = " ".join([str(user[n]["command"])] + [str(a) for a in user[n]["args"]])
    p = " ".join([str(proj[n]["command"])] + [str(a) for a in proj[n]["args"]])
    assert u == p, f"{n}: user {u!r} != project {p!r}"
print("user scope matches project .mcp.json for all 5 names")
EOF
check "6b: user-scope commands match project .mcp.json (no doctor clash)" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 7. Claude Code / posix_spawn does NOT shell-expand ~ — a rendered command or arg
#    that still carries a literal `~` would ENOENT at startup (see claude-governance.md §6.2).
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["mcpServers"]["review"]["command"].startswith("/"), (
    "review command is not absolute: " + d["mcpServers"]["review"]["command"])
for name, s in d["mcpServers"].items():
    for key in ("command",) + tuple(s.get("args") or []):
        if "~" in str(key):
            raise AssertionError(f"{name} carries an unexpanded '~': {key!r}")
print("no ~ in any governance server command/arg")
EOF
check "7: no literal ~ left in any governance server" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8. Repair step (2026-12-04): a repo .mcp.json hardcoding ANOTHER host's paths
#    (home dir missing here) must be auto-disabled per-project so the correct
#    user-scope servers win. A local-path file must be left untouched.
MCP_T="$TD/mcprepo"; mkdir -p "$MCP_T"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {"loop-governance": {"command": "/nonexistent-home/.steadfaste-fleet/venv/bin/python3", "args": ["/nonexistent-home/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py"], "env": {"AGENT_NAME": "x"}}}}
EOF
rm -f "$CJ"   # fresh state so the repair runs on a clean config
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "loop-governance" in dis, f"foreign server not disabled: {dis}"
print("foreign-path server disabled")
EOF
check "8a: foreign-path repo .mcp.json servers get disabled per-project" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8b. A repo .mcp.json whose paths resolve locally must NOT be disabled.
# The interpreter must be one that EXISTS here: /usr/bin/python3 is absent on
# python:3.12-slim (Debian; python in /usr/local/bin), where the repair step then
# rightly disabled the server and this case failed on Linux (cycle 12108).
LOCAL_PY="$(command -v python3)"
mkdir -p "$MCP_T/scripts"
printf '#!/usr/bin/env python3\n# minimal valid fixture (no-op)\npass\n' > "$MCP_T/scripts/task-mcp.py"
cat > "$MCP_T/.mcp.json" <<EOF
{"mcpServers": {"tasks": {"command": "$LOCAL_PY", "args": ["$MCP_T/scripts/task-mcp.py"], "env": {"AGENT_NAME": "x"}}}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "tasks" not in dis, f"local server wrongly disabled: {dis}"
print("local-path server untouched")
EOF
check "8b: local-path repo .mcp.json servers are never disabled" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8c. A MALFORMED repo .mcp.json must FAIL the install loudly (exit 1, stderr
#     message) — user scope is registered, but the broken file can still shadow
#     it, so silence would leave the agent broken.
printf '{ not valid json !!!' > "$MCP_T/.mcp.json"
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>"$TD/repair.err"
RC=$?
grep -q "mcp repair: ERROR" "$TD/repair.err" || { echo "  FAIL  8c: no stderr ERROR for malformed repo file"; FAILS=$((FAILS+1)); }
check "8c: malformed repo .mcp.json exits non-zero with a loud stderr ERROR" "$([ $RC -ne 0 ] && echo 1 || echo 0)"

# 8d. ADV-15583-1: a WRAPPER-form foreign entry (bash -c with another host's
# literal paths inside the text — the canonical wrapper is $HOME-portable, so a
# literal absolute home path is foreign) must be treated like a bare foreign
# token: the repair step DISABLES the project server and the copy step keeps
# the DIRECT user-scope form (no foreign path leaks into ~/.claude.json).
# Uses the PII-safe /nonexistent-home convention from 8a.
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {"tasks": {"command": "/bin/bash", "args": ["-c", "exec \"/nonexistent-home/.steadfaste-fleet/venv/bin/python3\" \"/nonexistent-home/.steadfaste-fleet/scripts/task-mcp.py\""]}}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "tasks" in dis, f"foreign wrapper server not disabled: {dis}"
user_tasks = d["mcpServers"]["tasks"]
rendered = user_tasks["command"] + " " + " ".join(user_tasks["args"])
assert "nonexistent-home" not in rendered, f"foreign path leaked into user scope: {rendered}"
print("foreign wrapper server disabled, user scope kept DIRECT")
EOF
check "8d: foreign-path WRAPPER text disabled + never copied to user scope" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8e. ADV-15583-2: VALID JSON in the wrong shape (mcpServers as a LIST) must
# neither crash the user-scope merge (falls back to DIRECT) nor pass silently
# (the repair step fails closed with the same loud ERROR as malformed JSON).
rm -f "$CJ"
printf '{"mcpServers": ["tasks", "review"]}' > "$MCP_T/.mcp.json"
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>"$TD/wrongshape.err"
RC=$?
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
for n in ("loop-governance", "review", "tasks", "executor", "agent-bus"):
    assert n in d["mcpServers"], f"{n} missing after wrong-shape fallback"
print("wrong-shape project file fell back to DIRECT user scope")
EOF
PYRC=$?
grep -q "mcp repair: ERROR" "$TD/wrongshape.err"
GRC=$?
check "8e: wrong-shape valid JSON -> loud ERROR + DIRECT fallback, no crash" "$([ $RC -ne 0 ] && [ $PYRC -eq 0 ] && [ $GRC -eq 0 ] && echo 1 || echo 0)"

# 8f. ADV-15583-1: an entry with NO command (url/sse-style) must not overwrite
# the DIRECT form with an empty-command server — the copy step skips it and the
# installer neither crashes nor registers a broken empty command.
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {"tasks": {"url": "http://example.com/sse", "headers": {"x": "y"}}}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
t = d["mcpServers"]["tasks"]
assert isinstance(t.get("command"), str) and t["command"].strip(), (
    f"empty-command server leaked into user scope: {t!r}")
assert "example.com" not in str(t), "url-style entry copied into user scope"
print("url-style entry skipped, DIRECT form kept")
EOF
check "8f: entry without command -> DIRECT form kept, no empty-command server" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8g. ADV-15592-1: an entry whose `args` is NOT a list of strings (a number
# element, a bare scalar, a dict) must not crash the copy or repair step —
# the copy step falls back to DIRECT and the repair step disables the server
# (fail-closed: a wrong-shape args is unverifiable and could shadow user scope).
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {"tasks": {"command": "/usr/bin/env", "args": [123]}}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>"$TD/wrongargs.err"
RC=$?
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
t = d["mcpServers"]["tasks"]
assert isinstance(t.get("command"), str) and t["command"].strip(), (
    f"wrong-shape args leaked a broken server into user scope: {t!r}")
assert "123" not in str(t.get("args")), "non-string arg copied into user scope"
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "tasks" in dis, f"wrong-shape-args server not disabled: {dis}"
print("wrong-shape args: DIRECT kept, server disabled, no crash")
EOF
PYRC=$?
check "8g: non-string args -> no crash, DIRECT form kept, server disabled" "$([ $RC -eq 0 ] && [ $PYRC -eq 0 ] && echo 1 || echo 0)"

# 8h. ADV-15596-1: an ABSENT `args` field is the NORMAL shape for a
# command-only stdio server ({command: x}) and a url/sse server (no command,
# no args) — those must NOT be disabled as if their paths were missing.
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {
  "stdio-only": {"command": "/usr/bin/env"},
  "url-only": {"url": "http://example.com/sse", "headers": {"x": "y"}}
}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "stdio-only" not in dis, f"command-only server wrongly disabled: {dis}"
assert "url-only" not in dis, f"url-only server wrongly disabled: {dis}"
print("absent-args servers never disabled")
EOF
check "8h: command-only + url-only servers (no args) are NOT disabled" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 8i. ADV-15596-1 (command/entry shape): a PRESENT non-string `command`
# (a list or a number) would crash local_path() at .startswith, and a
# non-dict entry would crash at .get — all fail closed: the server is
# disabled like any unverifiable entry, never a crash. ADV-15601-1 pins
# the falsy cases: null / "" / [] / 0 used to be coerced to {} and kept
# enabled by `cfg = cfg or {}`; they are non-dict and now disabled. A
# literal {} IS a dict and stays enabled (no tokens, nothing to check).
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<'EOF'
{"mcpServers": {
  "bad-cmd": {"command": 123, "args": []},
  "bad-entry": "just-a-string",
  "null-entry": null,
  "empty-string-entry": "",
  "empty-list-entry": [],
  "zero-entry": 0,
  "empty-dict-entry": {}
}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>"$TD/badshape.err"
RC=$?
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
for n in ("bad-cmd", "bad-entry", "null-entry", "empty-string-entry",
          "empty-list-entry", "zero-entry"):
    assert n in dis, f"{n} server not disabled: {dis}"
assert "empty-dict-entry" not in dis, "empty-dict entry wrongly disabled: %s" % dis
print("wrong-shape + falsy non-dict entries disabled; empty dict kept")
EOF
PYRC=$?
check "8i: non-string command / non-dict entry -> disabled, no crash" "$([ $RC -eq 0 ] && [ $PYRC -eq 0 ] && echo 1 || echo 0)"

# 8j. ADV-15601-1: the _FOREIGN regex stops at path delimiters (:, ;, =, ,)
# — a LOCAL path followed by a PATH-style assignment or a command separator
# must NOT be misread as foreign. `PATH=...:<rest>` and `x.py;` used to be
# captured whole, os.path.exists() failed on the composite, and a local
# server was wrongly disabled.
rm -f "$CJ"
cat > "$MCP_T/.mcp.json" <<EOF
{"mcpServers": {"tasks": {"command": "/bin/bash", "args": ["-c", "PATH=$LOCAL_PY:/usr/bin:$MCP_T exec $LOCAL_PY $MCP_T/scripts/task-mcp.py; echo ok"]}}}
EOF
MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
python3 - "$CJ" "$MCP_T" <<'EOF'
import json, sys
cj, repo = sys.argv[1:]
d = json.load(open(cj))
dis = d.get("projects", {}).get(repo, {}).get("disabledMcpjsonServers", [])
assert "tasks" not in dis, f"local PATH-assignment wrapper wrongly disabled: {dis}"
user_tasks = d["mcpServers"]["tasks"]
rendered = user_tasks["command"] + " " + " ".join(user_tasks["args"])
assert "task-mcp.py" in rendered, "local wrapper lost in user scope"
print("local PATH-assignment wrapper kept, not disabled")
EOF
check "8j: local path with PATH= / ; delimiters is NOT disabled" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 9. Usage defaults (task_event #472): opusplan model, compact window, Read deny rules.
#    Merge only: user choices win, other keys survive, second run changes nothing.
SET="$HOME_T/.claude/settings.json"
usage_case() { # usage_case <name> <settings-json-or-""> <python assertions on d>
  if [[ -n "$2" ]]; then printf '%s' "$2" > "$SET"; else rm -f "$SET"; fi
  rm -f "$MCP_T/.mcp.json"
  MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" >/dev/null 2>&1
  python3 - "$SET" <<EOF2
import json, sys
d = json.load(open(sys.argv[1]))
ALL = ["Read(node_modules/**)", "Read(.venv/**)", "Read(__pycache__/**)", "Read(dist/**)",
       "Read(*.min.js)", "Read(package-lock.json)", "Read(yarn.lock)", "Read(pnpm-lock.yaml)",
       "Read(poetry.lock)", "Read(uv.lock)", "Read(Cargo.lock)"]
deny = d["permissions"]["deny"]
assert all(r in deny for r in ALL), "missing deny rules: %s" % [r for r in ALL if r not in deny]
assert len(deny) == len(set(deny)), "duplicate deny rules"
$3
EOF2
  check "$1" "$([ $? -eq 0 ] && echo 1 || echo 0)"
}
usage_case "9a: fresh settings -> opusplan, window 200000, all deny rules" "" \
  'assert d["model"] == "opusplan" and d["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"'
usage_case "9b: existing model sonnet kept" '{"model":"sonnet"}' \
  'assert d["model"] == "sonnet"'
usage_case "9c: smaller window 150000 kept" '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"150000"}}' \
  'assert d["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "150000"'
usage_case "9d: larger window 1000000 lowered to 200000" '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"1000000"}}' \
  'assert d["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"'
usage_case "9e: non-integer window left alone" '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"lots"}}' \
  'assert d["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "lots"'
usage_case "9k: fresh settings -> subagents on sonnet" "" \
  'assert d["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"'
usage_case "9l: user subagent model kept" '{"env":{"CLAUDE_CODE_SUBAGENT_MODEL":"haiku"}}' \
  'assert d["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "haiku"'
usage_case "9f: CLAUDE_CODE_MAX_CONTEXT_TOKENS and other keys untouched" \
  '{"theme":"light","env":{"CLAUDE_CODE_MAX_CONTEXT_TOKENS":"500000","FOO":"bar"}}' \
  'assert d["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "500000" and d["env"]["FOO"] == "bar" and d["theme"] == "light"'
usage_case "9g: user deny rules kept first, order preserved" \
  '{"permissions":{"deny":["Bash(rm -rf /)","Read(uv.lock)"]}}' \
  'assert deny[0] == "Bash(rm -rf /)" and deny[1] == "Read(uv.lock)"'
# idempotent: a second run leaves the file byte-identical
cp "$SET" "$TD/settings.once"
SECOND="$(MCP_REPO_ROOT="$MCP_T" bash "$SCRIPT" 2>&1)"
case "$SECOND" in *"usage defaults already present"*) R9H=1 ;; *) R9H=0 ;; esac
check "9h: second run reports already present" "$R9H"
cmp -s "$SET" "$TD/settings.once"
check "9i: second run leaves settings.json byte-identical" "$([ $? -eq 0 ] && echo 1 || echo 0)"
bash "$SCRIPT" --remove >/dev/null 2>&1
python3 -c "
import json,sys
d=json.load(open('$SET'))
assert d['model']=='opusplan' and 'Read(uv.lock)' in d['permissions']['deny']"
check "9j: --remove leaves usage defaults alone" "$([ $? -eq 0 ] && echo 1 || echo 0)"

# 10. fleet-update runs the DEPLOYED copy (~/.steadfaste-fleet/scripts/), which is outside
# the clone. It must still find the clone's .mcp.json, or every deploy writes a second
# definition of the five servers and the doctor warns about it (2026-12-23).
DEP="$HOME_T/.steadfaste-fleet/scripts"; mkdir -p "$DEP" "$HOME_T/.steadfaste-fleet/state"
cp "$REPO/ops/scripts/install/"{install-claude-governance.sh,mcp-surface.inc.sh,paths.inc.sh} "$DEP/"
DEPLOYED="$DEP/install-claude-governance.sh"
same_as_repo() { # exit 0 when user scope equals the clone's .mcp.json for the 5 names
  python3 - "$CJ" "$REPO/.mcp.json" <<'EOF'
import json, sys
user, proj = (json.load(open(p))["mcpServers"] for p in sys.argv[1:3])
names = ("loop-governance", "review", "tasks", "executor", "agent-bus")
sys.exit(any((user[n]["command"], user[n]["args"]) != (proj[n]["command"], proj[n]["args"]) for n in names))
EOF
}
printf '%s\n' "$REPO" > "$HOME_T/.steadfaste-fleet/state/source-dir"
rm -f "$CJ"
env -u MCP_REPO_ROOT -u REPO -u FLEET_REPO bash "$DEPLOYED" >/dev/null 2>&1
same_as_repo
check "10a: deployed copy registers the clone's .mcp.json definitions" "$([ $? -eq 0 ] && echo 1 || echo 0)"
# No clone anywhere: the direct commands are registered, and the run says so.
rm -f "$CJ" "$HOME_T/.steadfaste-fleet/state/source-dir"
OUT10="$(env -u MCP_REPO_ROOT -u REPO -u FLEET_REPO bash "$DEPLOYED" 2>&1)"
case "$OUT10" in *"NOTE: no steadfaste-fleet .mcp.json found"*) R10B=1 ;; *) R10B=0 ;; esac
same_as_repo && R10B=0
python3 -c "import json;assert 'review' in json.load(open('$CJ'))['mcpServers']" || R10B=0
check "10b: no clone found -> direct commands registered, with a visible note" "$R10B"

echo
if [[ "$FAILS" -gt 0 ]]; then echo "$FAILS FAILED"; exit 1; fi
echo "ALL PASS"
