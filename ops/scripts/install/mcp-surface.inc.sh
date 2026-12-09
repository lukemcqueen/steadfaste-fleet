#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  mcp-surface.inc.sh — the ONE definition of the fleet MCP surface.
#
#  Sourced by every per-harness adapter (install-hermes-mcp.sh, install-codex-mcp.sh,
#  install-opencode-mcp.sh, install-fleet-mcp.sh). A server list copied into N
#  adapters is N lists that drift the moment one changes — the adapters convert a
#  CALLING CONVENTION and add no semantics, so the surface itself has one home.
#
#  PORTABILITY. Titus is macOS; every other host is Linux. Bash here is the
#  macOS stock 3.2, so: no associative arrays, no `mapfile`, no GNU `readlink -f`,
#  no `sed -i`, no `${var,,}`. Anything needing those goes through python3.
# ─────────────────────────────────────────────────────────────────────────────

MCP_SURFACE_VERSION="1"

# ── OS / interpreter resolution (macOS + Linux) ──────────────────────────────
host_os() {
  case "$(uname -s 2>/dev/null)" in
    Darwin) echo "macos" ;;
    Linux)  echo "linux" ;;
    *)      echo "other" ;;
  esac
}

# python3 first on PATH, else the Homebrew/Apple locations, else /usr/bin.
# On macOS the interpreter is frequently NOT on a non-interactive PATH even
# though it is installed (Homebrew lives at /opt/homebrew or /usr/local).
resolve_python() {
  if [[ -n "${PYTHON:-}" && -x "${PYTHON}" ]]; then
    printf '%s' "${PYTHON}"
    return 0
  fi
  local cand
  for cand in \
      "$(command -v python3 2>/dev/null || true)" \
      /opt/homebrew/bin/python3 \
      /usr/local/bin/python3 \
      /usr/bin/python3; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

# The harness CLI may be absent from PATH on a non-interactive macOS shell.
resolve_cli() {
  # $1 = bare command name
  local name="$1" cand
  if command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
    return 0
  fi
  # MCP_CLI_FALLBACK_DIRS (colon-separated) replaces the system fallback dirs —
  # set it EMPTY to search PATH and $HOME only. Lets a test model a host without
  # the CLI on a machine that has it in /opt/homebrew (2026-12-03).
  local fallback="${MCP_CLI_FALLBACK_DIRS-/opt/homebrew/bin:/usr/local/bin}" dir
  local -a cands=("${HOME}/.local/bin/${name}" "${HOME}/bin/${name}")
  local IFS_save="$IFS"; IFS=':'
  for dir in $fallback; do [[ -n "$dir" ]] && cands+=("${dir}/${name}"); done
  IFS="$IFS_save"
  for cand in "${cands[@]}"; do
    if [[ -x "$cand" ]]; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

# ── Claude Code presence: the ONE rule ───────────────────────────────────────
# Claude Code is installed when its CLI resolves (PATH, then resolve_cli's per-user
# and system fallbacks, then the legacy per-user install ~/.claude/local/claude), or
# when ~/.claude.json exists (Claude Code has run here). fleet-update runs the Claude
# installers from launchd/systemd/cron, where PATH is minimal — so PATH alone is
# never the test. Every Claude installer sources this; the doctor mirrors it in
# fleet_doctor/checks.py claude_code_present(), and tests/test_claude_presence_rule.py
# holds both to the same host layouts so the two cannot drift (cycle 12108).
claude_code_bin() {
  resolve_cli claude && return 0
  if [[ -x "${HOME}/.claude/local/claude" ]]; then
    printf '%s' "${HOME}/.claude/local/claude"
    return 0
  fi
  return 1
}

claude_code_present() {
  claude_code_bin >/dev/null 2>&1 || [[ -f "${HOME}/.claude.json" ]]
}

# Directory holding ops/scripts/lib/claude_settings.py — the one safe read-modify-write of
# ~/.claude/settings.json. Repo: <repo>/ops/scripts/lib, beside this helper's dir. Deployed:
# ~/.steadfaste-fleet/scripts/lib (fleet-update.sh registers it there).
claude_settings_lib_dir() {
  local here cand
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  for cand in "${here}/../lib" "${here}/lib" \
              "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/lib"; do
    if [[ -f "${cand}/claude_settings.py" ]]; then
      (cd "$cand" && pwd)
      return 0
    fi
  done
  return 1
}

# ── Orchestrator detection ───────────────────────────────────────────────────
# Hostname AND matching home dir — the fleet authority. This body is the SAME
# rule as fleet-update.sh `is_orch_host()` and os-config.sh FLEET_AGENT_TYPE:
# one rule, one shape. The env vars (AGENT_TYPE / IS_ORCHESTRATOR) grant NO
# orchestrator powers — they are spoofable (see fleet-update.sh:1472-1473) — and
# the dead `/etc/moses-host` marker this function used to check is created by
# nothing, so it returned FALSE on the orchestrator itself and every adapter that
# sources this include silently narrowed its surface to fleet-context-only on
# moses/esther. A host is an orchestrator iff its hostname is moses/esther AND its
# home is /home/<host>. macOS-safe: `getent` is absent on macOS, so _home falls
# back to $HOME for a Darwin host (it is not an orchestrator either way).
is_orchestrator() {
  local _host _user _home
  _host=$(hostname -s 2>/dev/null || echo "unknown")
  _user=$(id -un 2>/dev/null || echo "$USER")
  if command -v getent &>/dev/null; then
    _home=$(getent passwd "$_user" 2>/dev/null | cut -d: -f6)
  fi
  _home="${_home:-$HOME}"
  case "$_host" in
    moses|esther) [[ "$_home" == "/home/$_host" ]] && return 0 ;;
  esac
  return 1
}

# ── The surface ──────────────────────────────────────────────────────────────
# TAB-separated: name <TAB> deployed script <TAB> repo-relative source.
# The deployed path is what the harness must execute; the repo source is the
# fallback for a host running from a clone that has not been deployed yet.
#
# NOTE: this is the executable projection of the same surface declared in
# ops/install/harnesses/registry.yaml (`defaults.mcp_server`). A test pins the
# two together so neither can drift alone.
#
# ONE SURFACE ON EVERY HOST (operator decision 2026-12-09, cycle 12357: "all coding
# agents should be treated similarly"). claude, pi, codex, opencode and hermes get
# the same servers on an orchestrator and on a worker. The earlier orchestrator-only
# branch (d9b7d1f97, 2026-11-17) existed to quiet doctor warnings, not to guard
# anything: the boundary that matters is enforced INSIDE the servers (executor-mcp.py
# refuses data_tier 'full' to a non-orchestrator, R0.7 — pinned by
# tests/test_executor_mcp.py::test_policy_gate_denies_full_tier_for_worker), and
# fleet-bus-mcp.py connects lazily, so its startup handshake succeeds on a host
# without bus credentials (pinned by tests/test_uniform_mcp_surface.py).
# tests/test_uniform_mcp_surface.py holds every harness installer and the doctor to
# mcp_surface_lines + mcp_governance_lines.
mcp_surface_lines() {
  cat <<'SURFACE'
fleet-context	${HOME}/.steadfaste-fleet/scripts/fleet-context-mcp.py	mcp-servers/fleet-context-mcp.py
agent-bus	${HOME}/.steadfaste-fleet/scripts/fleet-bus-mcp.py	mcp-servers/fleet-bus-mcp.py
tasks	${HOME}/.steadfaste-fleet/scripts/task-mcp.py	mcp-servers/task-mcp.py
executor	${HOME}/.steadfaste-fleet/scripts/executor-mcp.py	mcp-servers/executor-mcp.py
SURFACE
}

# The governance pair: ONE server file (loop-gov-mcp.py) registered under two
# role-distinct names. TAB-separated like the surface, plus a 4th column of extra
# args. Kept apart from mcp_surface_lines because some adapters register the
# governance pair through a different path (install-claude-governance.sh for
# Claude Code, fleet-update.sh's loop-gov block for Hermes); codex and opencode
# read it from here. The name set is pinned by tests/test_uniform_mcp_surface.py.
mcp_governance_lines() {
  cat <<'GOVERNANCE'
loop-governance	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role loop-governance
review	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role review
GOVERNANCE
}

# Resolve a surface row to a real file path (deployed first, then repo source).
# Prints nothing when neither exists — the caller reports that as a fault.
mcp_surface_resolve() {
  # $1 = deployed path (unexpanded), $2 = repo-relative source, $3 = repo root
  local deployed="$1" src="$2" repo="$3"
  deployed="${deployed//\$\{HOME\}/${HOME}}"
  if [[ -f "$deployed" ]]; then
    printf '%s' "$deployed"
  elif [[ -n "$repo" && -f "${repo}/$src" ]]; then
    printf '%s' "${repo}/$src"
  fi
}

# The repo root, resolved WITHOUT readlink -f (absent on macOS).
mcp_surface_repo_root() {
  if [[ -n "${REPO:-}" ]]; then
    printf '%s' "${REPO}"
    return 0
  fi
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  # .../ops/scripts/install -> repo root is three levels up
  printf '%s' "$(cd "${here}/../../.." && pwd)"
}