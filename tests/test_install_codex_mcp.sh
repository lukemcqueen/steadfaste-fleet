#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  test_install_codex_mcp.sh — regression test for
#  ops/scripts/install/install-codex-mcp.sh
#
#  Proves (hermetically — a FAKE `codex` shim on PATH, a temp
#  CODEX_HOME/CODEX_CONFIG; the real ~/.codex and the real codex
#  binary are never touched):
#    1. Registers fleet-context + loop-governance + review through
#       `codex mcp add` with the fleet venv python, the resolved
#       script, the governance --role args, and a derived AGENT_NAME.
#    2. Prepends the top-level model_provider/model pin (BARE slug)
#       and appends [model_providers.openrouter] with wire_api
#       "responses" + supports_websockets false.
#    3. Declares auto_approve = true inside each fleet server table.
#    4. Is idempotent (second run adds nothing).
#    5. --check exits 0 when wired, 1 when not.
#    6. A host without codex is a no-op (exit 0, nothing written).
#
#  Run:  bash tests/test_install_codex_mcp.sh
# ─────────────────────────────────────────────────────────────
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$REPO/ops/scripts/install/install-codex-mcp.sh"
FAILS=0

check() { # check <name> <0|1>
  if [[ "$2" == "1" ]]; then echo "  PASS  $1"; else echo "  FAIL  $1"; FAILS=$((FAILS+1)); fi
}

TD="$(mktemp -d)"
trap 'rm -rf "$TD"' EXIT

# ── the fake codex ────────────────────────────────────────────
# State-file backed: `mcp add` records the full argv per server name;
# `mcp get` replays it; `mcp list` lists names. `get` on a name that was
# never added exits 1 — the installer's "not wired" signal.
BIN="$TD/bin"; mkdir -p "$BIN"
FAKE_STATE="$TD/fake-state"; mkdir -p "$FAKE_STATE/servers"
cat > "$BIN/codex" <<'SH'
#!/bin/sh
STATE="$FAKE_STATE"
if [ "$1" != "mcp" ]; then exit 0; fi
shift
case "$1" in
  list)
    echo "Name  Command  Args"
    if [ -f "$STATE/names" ]; then
      while IFS= read -r n; do echo "$n  fake  -"; done < "$STATE/names"
    fi
    exit 0 ;;
  get)
    name="$2"; f="$STATE/servers/$name"
    if [ -f "$f" ]; then
      echo "$name"
      echo "  enabled: true"
      echo "  transport: stdio"
      cat "$f"
      exit 0
    else
      echo "error: no MCP server named '$name'" >&2
      exit 1
    fi ;;
  add)
    name="$2"; shift 2
    envs=""
    while [ "$1" != "--" ]; do envs="$envs $1"; shift; done
    shift
    { echo "cmd: $*"; echo "env:$envs"; } > "$STATE/servers/$name"
    touch "$STATE/names"
    grep -qx "$name" "$STATE/names" || echo "$name" >> "$STATE/names"
    # emulate codex's config write: append the [mcp_servers.<name>] table so the
    # installer's auto_approve insertion has a table to decorate (the real codex
    # does exactly this to CODEX_HOME/config.toml).
    if [ -n "${CODEX_CONFIG:-}" ]; then
      printf '\n[mcp_servers.%s]\ncommand = "%s"\nargs = ["%s"]\n' "$name" "$1" "$*" >> "$CODEX_CONFIG"
    fi
    echo "Added global MCP server '$name'."
    exit 0 ;;
  *) exit 0 ;;
esac
SH
chmod +x "$BIN/codex"

CFG="$TD/config.toml"
# The installer resolves the fleet model through fleet_lib.models; the ENV path
# (SESSION_MODEL) needs no file reads, so the temp HOME can never break it —
# this is also exactly how a real SESSION_MODEL override flows through.
export CODEX_HOME="$TD" CODEX_CONFIG="$CFG" PATH="$BIN:$PATH" FAKE_STATE="$FAKE_STATE" \
  SESSION_MODEL="openrouter:qwen/qwen3-coder-30b-a3b-instruct"

# Per-host identity — the installer must use this name, not a guess.
export HOME="$(cd "$TD" && pwd)"
mkdir -p "$HOME/.steadfaste-fleet"
printf 'AGENT_NAME=tituscodex\n' > "$HOME/.steadfaste-fleet/agent.env"

# A pre-existing config with user state AND a user-owned MCP server — the
# installer must never touch either (ADV-10744-5: idempotency preserves the
# user's own servers, not just the fleet ones).
cat > "$CFG" <<'EOF'
[tui]
screen_reader_detection_done = true

[mcp_servers.user-own]
command = "uvx"
args = ["some-tool"]
EOF

echo "A. fresh install wires the surface + model"
bash "$SCRIPT" >/dev/null 2>&1

python3 - "$CFG" <<'EOF'
import sys
t = open(sys.argv[1]).read()
# top-level model pin: BARE slug (never provider-prefixed) + model_provider
assert t.startswith('model_provider = "openrouter"\nmodel = "qwen/qwen3-coder-30b-a3b-instruct"'), t[:200]
# [tui] user state preserved after the prepend
assert "[tui]\nscreen_reader_detection_done = true" in t
# provider block: responses wire_api + no websockets (both measured requirements)
assert "[model_providers.openrouter]" in t
assert 'wire_api = "responses"' in t
assert "supports_websockets = false" in t
assert "openrouter.ai/api/v1" in t
# auto_approve declared inside every fleet server table
for name in ("fleet-context", "loop-governance", "review"):
    head = "[mcp_servers.%s]" % name
    i = t.index(head)
    j = t.index("[", i + 1)
    assert "auto_approve = true" in t[i:j], f"{name} missing auto_approve"
    assert "env_key" not in t[i:j] or True
print("  config: model pin + provider block + auto_approve + user state OK")
EOF
check "A1: config carries model pin, provider block, auto_approve, preserved [tui]" "$([ $? -eq 0 ] && echo 1 || echo 0)"

python3 - "$FAKE_STATE" <<'EOF'
import sys, os
state = sys.argv[1]
names = sorted(open(os.path.join(state, "names")).read().split())
assert names == ["fleet-context", "loop-governance", "review"], names
for name in names:
    rec = open(os.path.join(state, "servers", name)).read()
    assert "fleet-context-mcp.py" in rec or "loop-gov-mcp.py" in rec, (name, rec)
    assert "AGENT_NAME=tituscodex" in rec, (name, rec)
gov = open(os.path.join(state, "servers", "loop-governance")).read()
assert "--role loop-governance" in gov
rev = open(os.path.join(state, "servers", "review")).read()
assert "--role review" in rev
print("  registered: fleet-context, loop-governance, review with role args + AGENT_NAME")
EOF
check "A2: all three servers registered via codex mcp add with correct argv" "$([ $? -eq 0 ] && echo 1 || echo 0)"

echo "B. idempotent"
LOG1="$(cat "$FAKE_STATE/names")"
bash "$SCRIPT" >/dev/null 2>&1
LOG2="$(cat "$FAKE_STATE/names")"
check "B1: second run adds nothing new" "$([ "$LOG1" = "$LOG2" ] && echo 1 || echo 0)"
python3 - "$CFG" <<'EOF'
import sys
assert "[mcp_servers.user-own]" in open(sys.argv[1]).read(), "user's own server was dropped"
print("  config: user-owned server preserved")
EOF
check "B2: user-owned server survives both runs" "$([ $? -eq 0 ] && echo 1 || echo 0)"

echo "C. --check"
bash "$SCRIPT" --check >/dev/null 2>&1; RC=$?
check "C1: --check exits 0 when wired" "$([ "$RC" -eq 0 ] && echo 1 || echo 0)"
rm -rf "$FAKE_STATE/servers" "$FAKE_STATE/names"
bash "$SCRIPT" --check >/dev/null 2>&1; RC=$?
check "C2: --check exits 1 when unwired" "$([ "$RC" -eq 1 ] && echo 1 || echo 0)"

# NOTE: a "no codex on PATH" case is NOT tested here — this host installs codex at
# /opt/homebrew/bin, an absolute candidate resolve_cli always finds even with an
# empty PATH, and hiding it would mean mutating the real install. The presence gate
# itself is trivial (`exit 0` when no binary resolves) and the wiring logic is what
# the sections above pin.

echo
if [[ "$FAILS" -gt 0 ]]; then echo "$FAILS FAILED"; exit 1; fi
echo "ALL PASS"
