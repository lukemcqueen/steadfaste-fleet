#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
# Steadfaste Fleet — Full System Installer
# https://github.com/lukemcqueen/steadfaste-fleet
#
# One-line install (clones the repo to ~/steadfaste-fleet, then runs the clone's
# own installer; git and python3 >= 3.11 are required first):
#  curl -fsSL https://raw.githubusercontent.com/lukemcqueen/steadfaste-fleet/main/ops/install/install.sh | bash
#
# Or from a clone (a ZIP download is not supported — the source dir must be a git clone):
#  git clone https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet
#  bash ~/steadfaste-fleet/ops/install/install.sh            [--check]
#
# Local path (plan I2/I3): preflight → root check → record the source dir →
#   deploy (fleet-update.sh --no-wire) → host stack → `fleet install` → `fleet doctor`.
# The lean path without the host stack is ops/install/quick-start.sh.
#
# Host stack: Ollama · Bun · mycortex · Langfuse† · Fleet Dashboard† ·
#      nginx† · Brain directory structure · Hermes plugin (if Hermes is present) ·
#      Web Cache · Offline Knowledge (kiwix ZIM) · Skills
# † Server profile only (FLEET_PROFILE=server). Laptop profile
#  (FLEET_PROFILE=laptop) skips Docker-dependent services.
#
# Platforms: macOS (native) · Linux (systemd) · Windows (scheduled tasks)
# Set FLEET_OS to override auto-detection: darwin, linux, windows
#
# Idempotent — safe to re-run. bash 3.2 compatible (macOS /bin/bash).
# ─────────────────────────────────────────────────────────────
set -euo pipefail

# ── I0: local or remote? (top level, before main) ────────────
# LOCAL iff ${BASH_SOURCE[0]} names an existing regular file whose canonical
# path ends in ops/install/install.sh. Under `curl … | bash` it is empty (or a
# non-file placeholder) → REMOTE. The caller's cwd never matters.
_FLEET_I0_SRC="${BASH_SOURCE[0]:-}"
FLEET_INSTALL_MODE="remote"
REPO_ROOT=""
if [[ -n "$_FLEET_I0_SRC" && -f "$_FLEET_I0_SRC" ]]; then
 _FLEET_I0_DIR="$(cd -P "$(dirname "$_FLEET_I0_SRC")" 2>/dev/null && pwd)" || _FLEET_I0_DIR=""
 if [[ -n "$_FLEET_I0_DIR" && "${_FLEET_I0_DIR}/$(basename "$_FLEET_I0_SRC")" == */ops/install/install.sh ]]; then
  FLEET_INSTALL_MODE="local"
  REPO_ROOT="$(cd -P "${_FLEET_I0_DIR}/../.." && pwd)"
 fi
fi

# Read version from VERSION file (single source of truth)
if [[ -n "$REPO_ROOT" && -f "${REPO_ROOT}/VERSION" ]]; then
 VERSION="$(cat "${REPO_ROOT}/VERSION")"
else
 VERSION="1.0.0" # fallback for remote/curl install
fi

# >>> fleet-inline:pre-clone
# The REMOTE path (plan I1) — the only code that runs before a clone exists, so
# it cannot source the helpers. It carries INLINED copies of:
#   _ic_seam_clone_url  ← fleet_seam FLEET_TEST_CLONE_URL   (paths.inc.sh)
#   _ic_abs             ← fleet_abs                         (paths.inc.sh)
#   _ic_path_inside     ← fleet_path_inside                 (paths.inc.sh)
#   _ic_is_source_root  ← fleet_is_source_root              (paths.inc.sh)
#   _ic_check_git       ← fleet_check_git                   (prereqs.inc.sh)
#   _ic_check_python    ← fleet_check_python                (prereqs.inc.sh)
# each pinned to its counterpart by a behavioural equality test
# (tests/install_paths/test_install_paths_install_sh.py). This block defines
# functions only; main() calls _fleet_remote_install.
_ic_deploy_dir() {
 printf '%s' "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}"
}

_ic_seam_clone_url() {
 local val="${FLEET_TEST_CLONE_URL:-}"
 if [[ -n "$val" ]]; then
  if [[ "${FLEET_TEST:-}" == "1" ]]; then
   printf '%s\n' "$val"
   return 0
  fi
  echo "warning: ignoring FLEET_TEST_CLONE_URL (FLEET_TEST is not 1)" >&2
 fi
 printf '%s\n' "https://github.com/lukemcqueen/steadfaste-fleet.git"
}

_ic_abs() {
 local p="${1:-}" rest="" base out
 if [[ "$p" != /* ]]; then
  echo "fleet_abs: not an absolute path: '${p}'" >&2
  return 1
 fi
 case "/${p}/" in
  */./*|*/../*)
   echo "fleet_abs: '.' or '..' component in: '${p}'" >&2
   return 1 ;;
 esac
 while [[ "$p" == */ && "$p" != "/" ]]; do p="${p%/}"; done
 base="$p"
 while [[ "$base" != "/" && ! -d "$base" ]]; do
  rest="/${base##*/}${rest}"
  base="${base%/*}"
  [[ -z "$base" ]] && base="/"
 done
 out="$(cd -P "$base" 2>/dev/null && pwd)" || {
  echo "fleet_abs: cannot resolve '${base}'" >&2
  return 1
 }
 if [[ "$out" == "/" ]]; then
  printf '%s\n' "${rest:-/}"
 else
  printf '%s\n' "${out}${rest}"
 fi
}

_ic_path_inside() {
 local c p
 c="$(_ic_abs "${1:-}" 2>/dev/null)" || return 1
 p="$(_ic_abs "${2:-}" 2>/dev/null)" || return 1
 [[ "$c" == "$p" ]] && return 0
 [[ "$p" == "/" ]] && return 0
 [[ "$c" == "$p"/* ]]
}

_ic_is_source_root() {
 local d deploy
 d="$(_ic_abs "${1:-}" 2>/dev/null)" || return 1
 [[ -f "$d/AGENTS.md" && -f "$d/ops/scripts/fleet-update.sh" && -e "$d/.git" ]] || return 1
 deploy="$(_ic_deploy_dir)"
 if _ic_path_inside "$d" "$deploy" || _ic_path_inside "$deploy" "$d"; then
  return 1
 fi
 return 0
}

_ic_check_git() {
 if git --version </dev/null >/dev/null 2>&1; then
  return 0
 fi
 echo "git is required — macOS: xcode-select --install; Linux: your package manager" >&2
 return 1
}

_ic_check_python() {
 local found major minor
 found="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' </dev/null 2>/dev/null || true)"
 major="${found%%.*}"
 minor="${found#*.}"
 if [[ "$found" =~ ^[0-9]+\.[0-9]+$ ]] && { (( major > 3 )) || (( major == 3 && minor >= 11 )); }; then
  return 0
 fi
 echo "python3 >= 3.11 is required (found ${found:-none}) — macOS: brew install python@3.12" >&2
 return 1
}

# _fleet_remote_install [args…] — plan I1 steps 1–6.
_fleet_remote_install() {
 local check=false a deploy src="" rec val="" cand url created="" d existing=true
 for a in "$@"; do
  [[ "$a" == "--check" ]] && check=true
 done
 printf "📡 Remote install — steadfaste-fleet installs from a git clone\n"
 # 1) preflight BEFORE any clone (report-only; bash >= 4 is left to the clone's
 #    own installer, which may offer brew — a host failing only that keeps the
 #    clone, and a rerun reaches step 4).
 if $check; then
  local prc=0
  _ic_check_git || prc=1
  _ic_check_python || prc=1
  [[ $prc -eq 0 ]] || { echo "preflight failed — nothing was written" >&2; return 1; }
 else
  _ic_check_git || { echo "nothing was written" >&2; return 1; }
  _ic_check_python || { echo "nothing was written" >&2; return 1; }
 fi
 # 2) SRC
 deploy="$(_ic_deploy_dir)"
 if [[ -n "${FLEET_REPO:-}" ]]; then
  src="$(_ic_abs "$FLEET_REPO")" || {
   echo "ERROR: FLEET_REPO must be an absolute path with no '.' or '..' component (got '${FLEET_REPO}') — nothing was written" >&2
   return 1
  }
 else
  rec="${deploy}/state/source-dir"
  if [[ -f "$rec" ]]; then
   IFS= read -r val <"$rec" || true
   val="${val#"${val%%[![:space:]]*}"}"
   val="${val%"${val##*[![:space:]]}"}"
   if _ic_is_source_root "$val"; then
    src="$(_ic_abs "$val")"
   else
    echo "warning: ignoring recorded source dir ${val}: not a steadfaste-fleet clone" >&2
   fi
  fi
  if [[ -z "$src" ]]; then
   for cand in "${HOME}/steadfaste-fleet" "${HOME}/git/steadfaste-fleet"; do
    if _ic_is_source_root "$cand"; then
     src="$(_ic_abs "$cand")"
     break
    fi
   done
  fi
  if [[ -z "$src" ]]; then
   src="$(_ic_abs "${HOME}/steadfaste-fleet")" || {
    echo "ERROR: cannot resolve \$HOME/steadfaste-fleet (HOME=${HOME}) — nothing was written" >&2
    return 1
   }
  fi
 fi
 if _ic_path_inside "$src" "$deploy" || _ic_path_inside "$deploy" "$src"; then
  echo "ERROR: the source dir ${src} and the deploy dir ${deploy} overlap — set FLEET_REPO to a path outside it; nothing was written" >&2
  return 1
 fi
 url="$(_ic_seam_clone_url)"
 if $check; then
  if [[ ! -e "$src" ]]; then
   echo "check: would clone ${url} into ${src}, then run its installer"
  elif ! _ic_is_source_root "$src"; then
   echo "check: ${src} exists and is not a steadfaste-fleet clone — set FLEET_REPO to another path" >&2
   return 1
  elif [[ ! -f "${src}/ops/scripts/install/paths.inc.sh" ]]; then
   echo "check: the clone at ${src} is older than this installer — run \`git -C ${src} pull --ff-only\` and rerun" >&2
   return 1
  else
   echo "check: would run the installer of the existing clone at ${src}"
  fi
  echo "check: nothing was written"
  return 0
 fi
 # 3) absent → clone (failure removes SRC and every parent this run created)
 if [[ ! -e "$src" ]]; then
  existing=false
  d="$(dirname "$src")"
  while [[ "$d" != "/" && ! -e "$d" ]]; do
   created="${d}"$'\n'"${created}"
   d="$(dirname "$d")"
  done
  if ! mkdir -p "$(dirname "$src")" || ! git clone --depth 1 "$url" "$src" </dev/null; then
   echo "ERROR: git clone ${url} into ${src} failed — nothing was kept" >&2
   rm -rf "$src"
   printf '%s' "$created" | awk 'NF' | sort -r | while IFS= read -r d; do rmdir "$d" 2>/dev/null || true; done
   return 1
  fi
 fi
 # 5) exists and is not a clone → abort, no exec
 if ! _ic_is_source_root "$src"; then
  echo "ERROR: ${src} exists and is not a steadfaste-fleet clone — set FLEET_REPO to another path" >&2
  return 1
 fi
 # 4) a clone that predates this contract → abort, nothing exec'd
 if [[ ! -f "${src}/ops/scripts/install/paths.inc.sh" ]]; then
  echo "ERROR: the clone at ${src} is older than this installer — run \`git -C ${src} pull --ff-only\` and rerun" >&2
  return 1
 fi
 if $existing; then
  echo "existing clone at ${src} — running its installer (this does not upgrade it; run \`fleet update\` to upgrade)"
 fi
 # 6) the clone's own installer takes the LOCAL path; stdin never the curl pipe
 exec bash "${src}/ops/install/install.sh" "$@" </dev/null
}
# <<< fleet-inline:pre-clone

# ── Colors ──────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; MAGENTA='\033[0;35m'; CYAN='\033[0;36m'
BOLD='\033[1m'; RESET='\033[0m'
STEP=0

# ── Path resolution helpers (host stack) ────────────────────
_scripts() { echo "${REPO_ROOT}/ops/scripts"; }
_offline() { echo "${REPO_ROOT}/ops/offline"; }
_core_gov() { echo "${REPO_ROOT}/core/governance"; }
_deploy() { echo "${REPO_ROOT}/ops/install/deploy"; }
_dashboard() { echo "${REPO_ROOT}/ops/services/dashboard"; }

# ── Output helpers ──────────────────────────────────────────
info() { printf "${GREEN}✓${RESET} %s\n" "$1"; }
warn() { printf "${YELLOW}⚠${RESET} %s\n" "$1" >&2; }
error() { printf "${RED}✗${RESET} %s\n" "$1"; }
header() {
 printf "\n${CYAN}${BOLD}━━━ %s ━━━${RESET}\n" "$1"
}
step() {
 STEP=$((STEP+1))
 printf "\n${MAGENTA}${BOLD}[%s/%s]${RESET} ${BOLD}%s${RESET}\n" "$STEP" "${TOTAL_STEPS:-10}" "$1"
}
ok()  { printf " ${GREEN}done${RESET}\n"; }
skip() { printf " ${YELLOW}skip${RESET} — %s\n" "$1"; }

# ── Python version probe ────────────────────────────────────
# HERMES NOW REQUIRES PYTHON 3.12+. Earlier versions (3.9, 3.10, 3.11)
# lack PEP 604 union syntax support and/or sqlite3 extension support.
# macOS ships 3.9.6 — its sqlite3 can't enable_load_extension (breaks sqlite-vec).
find_best_python() {
 local candidates="python3 python3.12 $(command -v python3.13 python3.14 2>/dev/null | tr '\n' ' ')"
 local found=""
 for candidate in $candidates; do
  if command -v "$candidate" &>/dev/null; then
   local ver
   ver=$("$candidate" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null)
   local major="${ver%.*}"
   local minor="${ver#*.}"
   if [[ "$major" -ge 3 && "$minor" -ge 12 ]] 2>/dev/null; then
    # Verify sqlite3 extension support
    if env -u PYTHONPATH -u PYTHONHOME "$candidate" -c 'import sqlite3; sqlite3.connect(":memory:").enable_load_extension(True)' 2>/dev/null; then
     found="$candidate"
     break
    fi
   fi
  fi
 done
 if [[ -z "$found" ]]; then
  # Fallback: use whatever python3 is available, warn
  found="python3"
  warn "No Python 3.12+ with sqlite3 extension support found — web_cache may fail"
  warn "Install with: brew install python@3.12 # 3.12 is the minimum for all Hermes projects"
 fi
 echo "$found"
}

# ─────────────────────────────────────────────────────────────
# Host stack (plan I3) — Ollama, brain, dashboard, nginx, … unchanged in WHAT it
# installs. Runs in a subshell under set -e (captured-and-continue): a failure
# here is named in the summary and the exit is non-zero, but `fleet install` and
# the doctor still run. FLEET_TEST_FAIL_AT=host-stack simulates a failure.
# ─────────────────────────────────────────────────────────────
_host_stack() {
fleet_fail_at host-stack || return 1
IFS=$'\n\t'
# Pre-existing host-stack steps resolve some repo files relative to SCRIPT_DIR
# (ops/install); kept as they were — the host stack's component list is unchanged.
SCRIPT_DIR="${REPO_ROOT}/ops/install"
# shellcheck source=../scripts/install/service-writer.sh
source "$(_scripts)/install/service-writer.sh"

# ─────────────────────────────────────────────────────────────
# 0. System Verification Check
# ─────────────────────────────────────────────────────────────
header "SYSTEM VERIFICATION"
CHECK_SCRIPT="$(_scripts)/install/check-system.sh"

if [[ -f "$CHECK_SCRIPT" ]]; then
 bash "$CHECK_SCRIPT" || {
  error "System verification failed. Review the issues above."
  error "Fix them and re-run install.sh"
  exit 1
 }
 printf "\n"
else
 warn "ops/scripts/install/check-system.sh not found — skipping verification"
 printf "\n"
fi

# ─────────────────────────────────────────────────────────────
# Prerequisites & Configuration
# ─────────────────────────────────────────────────────────────
header "PREREQUISITES"

# Profile: 'core' = minimum (default), 'laptop' = no Docker, 'server' = full stack
: "${FLEET_PROFILE:=core}"

if [[ "$FLEET_PROFILE" == "core" ]]; then
 info "Profile: core (minimal — loop-governance, Ollama, brain, skills)"
elif [[ "$FLEET_PROFILE" == "laptop" ]]; then
 info "Profile: laptop (lean — no Docker services)"
elif [[ "$FLEET_PROFILE" == "server" ]]; then
 info "Profile: server (full stack — Langfuse, Dashboard, nginx)"
else
 info "Profile: ${FLEET_PROFILE}"
fi

# User info
FLEET_USER="${FLEET_USER:-$USER}"
FLEET_USER_HOME="${FLEET_USER_HOME:-$HOME}"
BRAIN_DIR="${FLEET_USER_HOME}/brain"
FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME:-${FLEET_USER_HOME}/.steadfaste-fleet}"


# Brain sources — default is 'default' + optionally more
if [[ -z "${FLEET_SOURCES:-}" ]]; then
 # Single-user default
 FLEET_SOURCES="default"
 info "Brain sources: ${FLEET_SOURCES}"
 info " To add more sources (e.g. for multi-person), set FLEET_SOURCES before running:"
 info "  export FLEET_SOURCES='luke,amy,shared,default'"
fi

IFS=',' read -ra SOURCES <<< "$FLEET_SOURCES"
TOTAL_STEPS=27
STEP=0

# Hermes is OPTIONAL (plan E1): Hermes-only steps below are gated on fleet_has_hermes.

# Ensure package manager
if [[ "$FLEET_OS" == "macos" ]] && ! command -v brew &>/dev/null; then
 step "Installing Homebrew…"
 curl -fsSL --retry 3 --retry-delay 5 https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o /tmp/homebrew-install.sh
 /bin/bash /tmp/homebrew-install.sh
 rm -f /tmp/homebrew-install.sh
 if [[ "$(uname -m)" == "arm64" ]]; then
  eval "$(/opt/homebrew/bin/brew shellenv)"
 else
  eval "$(/usr/local/bin/brew shellenv)"
 fi
 ok
fi

# ─────────────────────────────────────────────────────────────
# 1. Ollama — local LLM server for embeddings
# ─────────────────────────────────────────────────────────────
step "Installing Ollama (local LLM server)"
bash "$(_scripts)/install/install-ollama.sh" install
ok

# Configure Ollama service
step "Configuring Ollama service"
bash "$(_scripts)/install/install-ollama.sh" service
ok

# Wait for Ollama to be ready
step "Waiting for Ollama to respond…"
bash "$(_scripts)/install/install-ollama.sh" wait
ok

# Pull embedding model
step "Pulling embedding model (nomic-embed-text:v1.5)"
bash "$(_scripts)/install/install-ollama.sh" embed nomic-embed-text:v1.5
ok

# ── Ollama security check ──────────────────────────────────
step "Checking Ollama network binding"
# Check if Ollama is accidentally exposed on 0.0.0.0
if command -v ss &>/dev/null; then
 if ss -tlnp 2>/dev/null | grep -q "0.0.0.0:11434"; then
  warn "⚠ OLLAMA IS EXPOSED TO YOUR NETWORK (0.0.0.0:11434)!"
  warn " This means any device on your LAN can access your LLM server."
  warn " Fixing by setting OLLAMA_HOST=127.0.0.1 in the service config…"
  # Fix: stop and restart with localhost-only binding
  if [[ "$FLEET_OS" == "macos" ]]; then
   launchctl unload "$HOME/Library/LaunchAgents/${OLLAMA_SERVICE_NAME:-com.ollama.serve}.plist" 2>/dev/null || true
   write_service "${OLLAMA_SERVICE_NAME:-com.ollama.serve}" \
    "$(command -v ollama) serve" \
    "$HOME" \
    "PATH=/usr/local/bin:/usr/bin:/bin HOME=${HOME} OLLAMA_HOST=127.0.0.1"
   launchctl load "$HOME/Library/LaunchAgents/${OLLAMA_SERVICE_NAME:-com.ollama.serve}.plist" 2>/dev/null || true
  elif [[ "$FLEET_OS" == "linux" ]]; then
   mkdir -p "$HOME/.config/systemd/user"
   cat > "$HOME/.config/systemd/user/ollama.service" <<OLLAMDEOF
[Unit]
Description=Ollama LLM Server (restricted to localhost)
After=network-online.target

[Service]
ExecStart=$(command -v ollama) serve
Environment=OLLAMA_HOST=127.0.0.1
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
OLLAMDEOF
   systemctl --user daemon-reload 2>/dev/null || true
   systemctl --user restart ollama 2>/dev/null || true
  fi
  printf "\n"
  warn "${RED}${BOLD}‼ SECURITY FIX APPLIED ‼${RESET}"
  warn "${YELLOW}OLLAMA WAS EXPOSED TO YOUR NETWORK! We've fixed it by restarting"
  warn "with OLLAMA_HOST=127.0.0.1 so it only listens on localhost."
  warn "Read more in docs/SECURITY.md${RESET}"
  printf "\n"
 else
  info "Ollama is bound to localhost only — secure"
 fi
elif command -v lsof &>/dev/null; then
 if lsof -iTCP:11434 -sTCP:LISTEN -P -n 2>/dev/null | grep -qE "\*:11434|0\.0\.0\.0"; then
  warn "⚠ OLLAMA IS EXPOSED TO YOUR NETWORK! Fixing…"
  # Same fix logic as above
  if [[ "$FLEET_OS" == "macos" ]]; then
   launchctl unload "$HOME/Library/LaunchAgents/${OLLAMA_SERVICE_NAME:-com.ollama.serve}.plist" 2>/dev/null || true
   write_service "${OLLAMA_SERVICE_NAME:-com.ollama.serve}" \
    "$(command -v ollama) serve" \
    "$HOME" \
    "PATH=/usr/local/bin:/usr/bin:/bin HOME=${HOME} OLLAMA_HOST=127.0.0.1"
   launchctl load "$HOME/Library/LaunchAgents/${OLLAMA_SERVICE_NAME:-com.ollama.serve}.plist" 2>/dev/null || true
  fi
  printf "\n"
  warn "${RED}${BOLD}‼ SECURITY FIX APPLIED ‼${RESET}"
  warn "${YELLOW}OLLAMA WAS EXPOSED TO YOUR NETWORK! We've fixed it by restarting"
  warn "with OLLAMA_HOST=127.0.0.1 so it only listens on localhost."
  warn "Read more in docs/SECURITY.md${RESET}"
  printf "\n"
 else
  info "Ollama is bound to localhost only — secure"
 fi
else
 # Fallback: try curl to 0.0.0.0 to detect exposure
 if curl -s --connect-timeout 2 http://0.0.0.0:11434/api/tags >/dev/null 2>&1; then
  warn "⚠ OLLAMA MAY BE EXPOSED TO YOUR NETWORK!"
  warn " Could reach Ollama via 0.0.0.0. Ensure OLLAMA_HOST=127.0.0.1 is set."
  warn " Check docs/SECURITY.md for details."
 else
  info "Ollama does not appear to be exposed — secure"
 fi
fi
ok

# ─────────────────────────────────────────────────────────────
# 2. Bun — JS runtime (kept for legacy brain / offline-cascade compat)
#    NOTE: mycortex (the brain) is pure Python — Bun is not required
#    for the knowledge brain anymore. Installed only for tools that
#    still detect it (offline_knowledge fallback path).
# ─────────────────────────────────────────────────────────────
step "Installing Bun"
if command -v bun &>/dev/null || [[ -x "${FLEET_USER_HOME}/.bun/bin/bun" ]]; then
 skip "already installed — $(bun --version 2>/dev/null || echo 'bun found')"
else
 curl -fsSL --retry 3 --retry-delay 5 https://bun.sh/install -o /tmp/bun-install.sh
 bash /tmp/bun-install.sh
 rm -f /tmp/bun-install.sh
 # Ensure bun is in PATH for subsequent steps
 export PATH="${FLEET_USER_HOME}/.bun/bin:$PATH"
 ok
fi

# Ensure bun is in PATH
if ! command -v bun &>/dev/null; then
 export PATH="${FLEET_USER_HOME}/.bun/bin:$PATH"
fi

# ─────────────────────────────────────────────────────────────
# 3. mycortex — Knowledge Brain (legacy brain DECOMMISSIONED 2026-08-02)
# ─────────────────────────────────────────────────────────────
# The knowledge brain is mycortex: markdown-in-git as source of truth,
# mycortex-postgres (:15432) as the query index, thin Python CLI + cron as
# plumbing. No legacy brain binary, no autopilot daemon.

# ── mycortex Postgres container ─────────────────────────────
# Dedicated steadfaste-fleet-owned Postgres (NOT the langfuse stack).
step "Starting mycortex-postgres (knowledge brain index)"
MYFLEET_COMPOSE_DIR="${FLEET_DEPLOY_HOME}"
if docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^mycortex-postgres$'; then
 skip "mycortex-postgres already running"
else
 # Copy compose from repo if not exists
 if [[ ! -f "${MYFLEET_COMPOSE_DIR}/docker-compose.mycortex.yml" ]]; then
  # From THIS clone (never a curl of main: the clone is the source of truth).
  mkdir -p "${MYFLEET_COMPOSE_DIR}"
  cp "$(_deploy)/docker-compose.mycortex.yml" "${MYFLEET_COMPOSE_DIR}/docker-compose.mycortex.yml"
 fi
 # Ensure password var exists (generate if missing)
 if ! grep -q '^MYFLEET_PG_PASSWORD=' "${MYFLEET_COMPOSE_DIR}/.env" 2>/dev/null; then
   echo "MYFLEET_PG_PASSWORD=$(openssl rand -hex 20)" >> "${MYFLEET_COMPOSE_DIR}/.env"
   chmod 600 "${MYFLEET_COMPOSE_DIR}/.env"
 fi
 (cd "${MYFLEET_COMPOSE_DIR}" && docker compose -f docker-compose.mycortex.yml up -d 2>&1) | sed 's/^/    /'
 ok
fi

# ── Apply mycortex schema migrations ────────────────────────
step "Applying mycortex schema migrations"
MYFLEET_CLI="${FLEET_DEPLOY_HOME}/scripts/mycortex"
if [[ -x "$MYFLEET_CLI" ]]; then
 if "$MYFLEET_CLI" doctor --json 2>/dev/null | grep -q '"ok": true'; then
  skip "mycortex schema up to date"
 else
  python3 "${SCRIPT_DIR}/../services/mycortex/migrate.py" --db-name mycortex 2>&1 | sed 's/^/    /' || \
   warn "migrate.py failed — run it manually after install"
  ok
 fi
else
 info " mycortex CLI not deployed yet (deployed later in install) — migrations run on first fleet-update"
fi

# ── Ensure bun is in PATH via ~/.local/bin (legacy brain no longer installed) ──
step "Adding bun symlink to ~/.local/bin/"
LOCAL_BIN="${FLEET_USER_HOME}/.local/bin"
BUN_BIN="${FLEET_USER_HOME}/.bun/bin"
if [[ -d "$BUN_BIN" ]]; then
 mkdir -p "$LOCAL_BIN"
 for _tool in bun; do
  if [[ -f "${BUN_BIN}/${_tool}" ]] && [[ ! -f "${LOCAL_BIN}/${_tool}" ]]; then
   ln -sf "${BUN_BIN}/${_tool}" "${LOCAL_BIN}/${_tool}" 2>/dev/null || true
   info " Linked ${_tool} → ${LOCAL_BIN}/${_tool}"
  fi
 done
 # Ensure ~/.local/bin is in PATH for the rest of the script
 export PATH="${LOCAL_BIN}:$PATH"
fi
ok

# ─────────────────────────────────────────────────────────────
# 4. Brain Directory Structure
# ─────────────────────────────────────────────────────────────
step "Creating brain directory structure"

# Default MECE structure for each source
MECE_DIRS="archive civic companies concepts conversations deals hiring household ideas inbox media meetings org people personal programs projects prompts sources writing"

for source in "${SOURCES[@]}"; do
 source_dir="${BRAIN_DIR}/${source}"
 if [[ -d "$source_dir" ]]; then
  skip "${source} — already exists"
 else
  mkdir -p "$source_dir"
  for dir in $MECE_DIRS; do
   mkdir -p "${source_dir}/${dir}" 2>/dev/null || true
  done

  # Create index.md with schema docs
  if [[ ! -f "${source_dir}/index.md" ]]; then
   cat > "${source_dir}/index.md" <<INDEXEOF
# Brain Source: ${source}

## Schema

| Directory | Purpose |
|-----------|---------|
| archive/ | Old / resolved items |
| civic/ | Civic, community, volunteering |
| companies/ | Companies, vendors, orgs |
| concepts/ | Ideas, frameworks, mental models |
| conversations/ | Chat transcripts, meeting notes |
| deals/ | Deals, contracts, agreements |
| hiring/ | Hiring, candidates, interviews |
| household/ | Home, family, chores, logistics |
| ideas/ | Raw ideas, brainstorming |
| inbox/ | Capture zone — unprocessed notes |
| media/ | Books, articles, podcasts |
| meetings/ | Meeting notes, agendas |
| org/ | Organization structure, roles |
| people/ | People, contacts, relationships |
| personal/ | Personal notes, journal |
| programs/ | Programs, courses, training |
| projects/ | Active projects, tasks |
| prompts/ | Saved prompts, templates |
| sources/ | Reference material, links |
| writing/ | Long-form writing, drafts |

## Source Type

- **federated:** \`true\` → auto-searched on every query
- **federated:** \`false\` → searched only with \`--source ${source}\`

---

*Created by Steadfaste Fleet installer v${VERSION}*
INDEXEOF
  fi
  info " Created ${source_dir}/"
  # Init git repo — mycortex requires git for each brain source
  git -C "${source_dir}" init 2>/dev/null || true
  git -C "${source_dir}" add -A 2>/dev/null || true
  git -C "${source_dir}" commit -m "init: ${source} brain source" 2>/dev/null || true
 fi
done

# Create lessons directory for bug-fix lesson database
mkdir -p "${BRAIN_DIR}/lessons"
info " Created ${BRAIN_DIR}/lessons/"

# Create answers directory for LLM answer cache
mkdir -p "${BRAIN_DIR}/answers"
info " Created ${BRAIN_DIR}/answers/"

# ─────────────────────────────────────────────────────────────
# 5. Brain .gitignore — Protect memory and secrets per source
# ─────────────────────────────────────────────────────────────
step "Adding .gitignore to brain sources"
GITIGNORE_TEMPLATE="${SCRIPT_DIR}/docs/templates/gitignore.brain"
GITIGNORE_SRC=""
if [[ -f "$GITIGNORE_TEMPLATE" ]]; then
 GITIGNORE_SRC="$GITIGNORE_TEMPLATE"
fi
for source in "${SOURCES[@]}"; do
 source_dir="${BRAIN_DIR}/${source}"
 if [[ ! -d "$source_dir" ]]; then
  continue
 fi
 if [[ -f "${source_dir}/.gitignore" ]]; then
  skip "${source} — .gitignore already exists"
 elif [[ -n "$GITIGNORE_SRC" ]]; then
  cp "$GITIGNORE_SRC" "${source_dir}/.gitignore"
  info " Added .gitignore to ${source}/"
 else
  # Write inline fallback
  cat > "${source_dir}/.gitignore" <<GITEOF
# Steadfaste Fleet brain source — never commit per-instance memory or secrets
MEMORY.md
USER.md
.env
.env.*
*.pem
*.key
*.cert
.DS_Store
Thumbs.db
GITEOF
  info " Created inline .gitignore for ${source}/"
 fi
done
ok

# ─────────────────────────────────────────────────────────────
# 6. mycortex Sources & Sync Cron
# ─────────────────────────────────────────────────────────────
step "Configuring mycortex sources"

MYFLEET_CLI="${FLEET_DEPLOY_HOME}/scripts/mycortex"
if [[ ! -x "$MYFLEET_CLI" ]]; then
 warn "mycortex CLI not found at ${MYFLEET_CLI} — sources configured on first fleet-update"
else
 for source in "${SOURCES[@]}"; do
  source_dir="${BRAIN_DIR}/${source}"
  # Skip builtin 'default' source (mycortex refuses to remove it; it is a
  # placeholder with no local_path — synced by the CLI's empty-path branch).
  if [[ "${source}" == "default" ]]; then
   skip "'default' mycortex source is built-in (placeholder)"
   continue
  fi
  # Check if source already registered
  if "$MYFLEET_CLI" sources list 2>/dev/null | grep -q "\"name\": \"${source}\""; then
   skip "mycortex source '${source}' already configured"
  else
   # Init git repo in source dir if not already (mycortex git mode)
   if [[ ! -d "${source_dir}/.git" ]]; then
    git -C "${source_dir}" init 2>/dev/null || true
    git -C "${source_dir}" add -A 2>/dev/null || true
    git -C "${source_dir}" commit -m "initial brain state" 2>/dev/null || true
   fi
   "$MYFLEET_CLI" sources add "${source}" "${source_dir}" 2>/dev/null || \
    warn "Failed to add source '${source}' — run: mycortex sources add ${source} ${source_dir}"
   info " Added mycortex source: ${source}"
  fi
 done
 # Register the answers cache source (local-only, not a git source)
 ANSWERS_DIR="${BRAIN_DIR}/answers"
 if [[ -d "$ANSWERS_DIR" ]]; then
   if "$MYFLEET_CLI" sources list 2>/dev/null | grep -q '"answers"'; then
     skip "mycortex source 'answers' already configured"
   else
     "$MYFLEET_CLI" sources add "answers" "$ANSWERS_DIR" --mode local 2>/dev/null || \
       warn "Failed to add source 'answers' — run: mycortex sources add answers ${ANSWERS_DIR}"
     info " Added mycortex source: answers (answer cache)"
   fi
 fi
 ok
fi

# Note: the mycortex sync cron (agent-mycortex-sync) is registered by
# install-crons.sh — every 15 min, per-host. No daemon needed.

# ─────────────────────────────────────────────────────────────
# 7. Hermes mycortex Plugin (/brain slash command) — Hermes only (E1)
# ─────────────────────────────────────────────────────────────
step "Installing mycortex Hermes plugin (/brain command)"

PLUGIN_DIR="${FLEET_DEPLOY_HOME}/plugins/mycortex-command"
if ! fleet_has_hermes; then
 skip "Hermes not present on this host — plugin not needed"
elif [[ -f "${PLUGIN_DIR}/__init__.py" ]]; then
 skip "plugin already installed"
else
 mkdir -p "$PLUGIN_DIR"
 # Copied from THIS clone (REPO_ROOT) — never a hardcoded ~/steadfaste-fleet.
 if [[ -f "${REPO_ROOT}/plugins/mycortex-command/__init__.py" ]]; then
  cp "${REPO_ROOT}/plugins/mycortex-command/__init__.py" "${PLUGIN_DIR}/__init__.py"
  cp "${REPO_ROOT}/plugins/mycortex-command/plugin.yaml" "${PLUGIN_DIR}/plugin.yaml"
  info " Plugin copied from ${REPO_ROOT}"
  info "Plugin written to ${PLUGIN_DIR}/"
  info " Run /reset or /new in Hermes to activate"
  ok
 else
  warn "plugins/mycortex-command missing from ${REPO_ROOT} — nothing written; fleet-update.sh deploys it"
 fi
fi

# ─────────────────────────────────────────────────────────────
# 8. Fleet scripts — deployed by fleet-update.sh (the deploy step ran first)
# ─────────────────────────────────────────────────────────────
# The per-script copies and their stale inline heredoc fallbacks that lived here
# are gone (plan E1): every one of those scripts is in fleet-update.sh's register
# map, and the deploy step runs before the host stack.
# What this step used to do, and who does it now (plan I2/I5, E1; cycle 11920):
#   the daily update job, git hooks + per-repo pins  → `fleet install`
#       (fleet.py _install_host_wiring; COVERED BY tests/install_paths/test_install_paths_fleet_cli.py)
#   the Hermes crons                                → `fleet install` when hermes is allowed and invocable
#       (COVERED BY test_install_paths_fleet_cli.py::test_install_hermes_crons_gate)
#   the orchestrator crons                          → `fleet install` on orchestrator hosts (same gate)
#       (fleet.py _install_orch_crons; COVERED BY tests/install_paths/test_install_paths_crons.py)
#   the agent-learning job                          → agent-learning-collector, a Hermes cron that
#       install-crons.sh creates; the send-agent-learning cron installer this step called was
#       retired and deleted in cec52ee83 (COVERED BY test_install_paths_crons.py)
#   the tasks + loop-governance Hermes MCP servers  → the Hermes adapter install-hermes-mcp.sh, run by
#       `fleet install` (addendum M3; COVERED BY tests/install_paths/test_install_paths_mcp.py)
# install.sh runs `fleet install` exactly once after the host stack.
step "Fleet scripts (deployed by fleet-update.sh)"
SCRIPTS_DIR="${FLEET_DEPLOY_HOME}/scripts"
mkdir -p "$SCRIPTS_DIR"
EVALS_DIR="${FLEET_DEPLOY_HOME}/evals"
mkdir -p "$EVALS_DIR/traces" "$EVALS_DIR/reports"
info "Scripts directory: ${SCRIPTS_DIR}"
ok

# ─────────────────────────────────────────────────────────────
# 9. Hermes Memory — NOT seeded by Cortex (2026-08-05)
# ─────────────────────────────────────────────────────────────
# MEMORY.md / USER.md are Hermes-owned: Hermes reads ~/.hermes/memories/
# and creates the files on its first memory write. Cortex must NOT seed or
# deploy a memory copy — a deploy-registered seed clobbered live memory on
# every fleet-update (7× on 2026-08-05, because the live file is
# personalized and the deploy overwrote it with the blank template). The
# seed templates remain in docs/templates/ for reference only.
step "Hermes memory (Hermes-owned — no cortex seed)"
info "  MEMORY.md/USER.md bootstrap left to Hermes (~/.hermes/memories/)"

# Seed SOUL.md from template if it doesn't exist yet
SEED_SOUL="${SCRIPT_DIR}/docs/templates/SOUL.md"
HERMES_AGENT_DIR="${HOME}/.hermes"
if ! fleet_has_hermes; then
 skip "Hermes not present on this host — no SOUL.md seed"
elif [[ -f "$SEED_SOUL" ]] && [[ ! -f "${HERMES_AGENT_DIR}/SOUL.md" ]]; then
 mkdir -p "$HERMES_AGENT_DIR"
 cp "$SEED_SOUL" "${HERMES_AGENT_DIR}/SOUL.md"
 info " Created SOUL.md from seed template"
 info " → Edit ~/.hermes/SOUL.md with your identity and behavioral principles"
else
 skip "SOUL.md already exists or template not found"
fi

# Seed memory scoring rubric
SEED_MEMORY_README="${SCRIPT_DIR}/docs/templates/memory-readme.seed.md"
MEMORY_DOC_DIR="${FLEET_DEPLOY_HOME}/memory"
if [[ -f "$SEED_MEMORY_README" ]] && [[ ! -f "${MEMORY_DOC_DIR}/README.md" ]]; then
 mkdir -p "$MEMORY_DOC_DIR"
 cp "$SEED_MEMORY_README" "${MEMORY_DOC_DIR}/README.md"
 info " Created memory/README.md from seed template"
else
 skip "memory/README.md already exists or template not found"
fi

# memory/README.md is fleet-owned — seeded by fleet-update register map.
ok

# ─────────────────────────────────────────────────────────────
# 10. Install Hermes Skills — Shared skills from the repo
# ─────────────────────────────────────────────────────────────
step "Installing Hermes skills from repo"
SKILLS_REPO="${SCRIPT_DIR}/../skills"
SKILLS_DEST_DIR="${FLEET_DEPLOY_HOME}/skills"
if [[ -d "$SKILLS_REPO" ]]; then
 count=0
 while IFS= read -r -d '' skill_file; do
  # Compute destination path relative to skills/ dir
  rel_path="${skill_file#$SKILLS_REPO/}"
  dest="${SKILLS_DEST_DIR}/${rel_path}"
  dest_dir="$(dirname "$dest")"
  if [[ ! -f "$dest" ]]; then
   mkdir -p "$dest_dir"
   cp "$skill_file" "$dest"
   count=$((count + 1))
  fi
 done < <(find "$SKILLS_REPO" -name "SKILL.md" -type f -print0)
 # Also copy reference files
 while IFS= read -r -d '' ref_file; do
  rel_path="${ref_file#$SKILLS_REPO/}"
  dest="${SKILLS_DEST_DIR}/${rel_path}"
  dest_dir="$(dirname "$dest")"
  if [[ ! -f "$dest" ]]; then
   mkdir -p "$dest_dir"
   cp "$ref_file" "$dest"
  fi
 done < <(find "$SKILLS_REPO" -path "*/references/*" -type f -print0)
 info " Installed ${count} skills (skipped existing)"
else
 skip "no skills/ directory in repo"
fi
ok

# ─────────────────────────────────────────────────────────────
# 12c. Post-Merge Hook — Auto-deploy after git pull (this clone only)
# ─────────────────────────────────────────────────────────────
# The git hooks for every repo (and the per-repo pins) come from `fleet install`.
POST_MERGE_SRC="${REPO_ROOT}/ops/install/hooks/post-merge"
if [[ ! -f "$POST_MERGE_SRC" ]]; then
 skip "post-merge hook not found at ${POST_MERGE_SRC}"
elif ! POST_MERGE_DIR="$(fleet_repo_hooks_dir "$REPO_ROOT" 2>&1)" || [[ -z "$POST_MERGE_DIR" ]]; then
 warn "post-merge hook NOT installed: cannot resolve the hooks dir of ${REPO_ROOT} through git (${POST_MERGE_DIR:-no output})"
else
 step "Installing post-merge hook (auto fleet-update after git pull)…"
 mkdir -p "$POST_MERGE_DIR"
 cp "$POST_MERGE_SRC" "${POST_MERGE_DIR}/post-merge"
 chmod +x "${POST_MERGE_DIR}/post-merge"
 info " Installed: ${POST_MERGE_DIR}/post-merge → auto-runs fleet-update.sh after every pull"
fi

# ─────────────────────────────────────────────────────────────
# 12. Web Cache — Local Semantic Web Cache
# ─────────────────────────────────────────────────────────────
step "Installing Web Cache (semantic web result cache)"
WEB_CACHE_REPO="${SCRIPT_DIR}/../ops/web-cache"
WEB_CACHE_DEST="${FLEET_DEPLOY_HOME}/web-cache"
HERMES_BIN="${FLEET_DEPLOY_HOME}/bin"
if [[ -d "$WEB_CACHE_REPO" ]]; then
 mkdir -p "$WEB_CACHE_DEST" "$HERMES_BIN"
 # Copy the Python tool
 cp "${WEB_CACHE_REPO}/web_cache.py" "$WEB_CACHE_DEST/"
 chmod +x "${WEB_CACHE_DEST}/web_cache.py"
 # Copy the wrapper script
 cp "${WEB_CACHE_REPO}/web_cache.sh" "$WEB_CACHE_DEST/"
 chmod +x "${WEB_CACHE_DEST}/web_cache.sh"
 # Create symlink in hermes bin directory
 ln -sf "${WEB_CACHE_DEST}/web_cache.sh" "${HERMES_BIN}/web_cache"
 info " Installed web cache tool"
 # Create the venv if not exists
 if [[ ! -d "${WEB_CACHE_DEST}/.venv" ]]; then
  BEST_PY=$(find_best_python)
  info " Using $BEST_PY for web-cache venv"
  $BEST_PY -m venv "${WEB_CACHE_DEST}/.venv" 2>/dev/null
  "${WEB_CACHE_DEST}/.venv/bin/pip" install sqlite-vec requests 2>/dev/null && \
   info " Created venv with sqlite-vec + requests"
 else
  skip " venv already exists"
 fi
 # Initialize the cache DB
 "${WEB_CACHE_DEST}/.venv/bin/python3" "${WEB_CACHE_DEST}/web_cache.py" stats >/dev/null 2>&1 && \
  info " Cache DB initialized"
else
 skip "no ops/web-cache/ directory in repo"
fi
ok

# ─────────────────────────────────────────────────────────────
# 12. Langfuse — LLM Observability (Docker Compose)
# ─────────────────────────────────────────────────────────────
if [[ "$FLEET_PROFILE" == "server" ]]; then
step "Installing Langfuse (LLM observability)"

LANGFUSE_DIR="${FLEET_USER_HOME}/langfuse"
LANGFUSE_COMPOSE="${FLEET_USER_HOME}/langfuse/docker-compose.yml"

if [[ -d "$LANGFUSE_DIR" ]] && docker ps --format '{{.Names}}' 2>/dev/null | grep -q "langfuse"; then
 skip "Langfuse already running"
else
 mkdir -p "$LANGFUSE_DIR"

 # Copy docker-compose from repo if not exists
 if [[ ! -f "$LANGFUSE_COMPOSE" ]]; then
  # Check if we're in the repo
  # From THIS clone (never a curl of main).
  cp "$(_deploy)/docker-compose.langfuse.yml" "$LANGFUSE_COMPOSE"
 fi

 # Generate secrets if .env doesn't exist
 LANGFUSE_ENV="${LANGFUSE_DIR}/.env"
 if [[ ! -f "$LANGFUSE_ENV" ]]; then
  cat > "$LANGFUSE_ENV" <<ENVFILE
# Langfuse secrets — generated by steadfaste-fleet installer
# WARNING: Change these if you shared access to this machine!
LANGFUSE_SALT=$(openssl rand -hex 32)
LANGFUSE_SECRET_KEY=$(openssl rand -hex 32)
LANGFUSE_NEXTAUTH_SECRET=$(openssl rand -hex 32)
LANGFUSE_POSTGRES_PASSWORD=$(openssl rand -hex 20)
LANGFUSE_CLICKHOUSE_PASSWORD=$(openssl rand -hex 16)
LANGFUSE_REDIS_AUTH=$(openssl rand -hex 32)
LANGFUSE_ENCRYPTION_KEY=$(openssl rand -hex 32)
LANGFUSE_MINIO_ACCESS_KEY=$(openssl rand -hex 16)
LANGFUSE_MINIO_SECRET_KEY=$(openssl rand -hex 32)

# Initial project API keys (auto-created on first run)
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-$(openssl rand -hex 16)
LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-$(openssl rand -hex 32)
LANGFUSE_INIT_PROJECT_NAME=Hermes Agent
ENVFILE
  chmod 600 "$LANGFUSE_ENV"
 fi

 # Start Langfuse
 cd "$LANGFUSE_DIR"
 if docker compose up -d 2>&1; then
  ok
  info " Langfuse starting — wait ~30s for all containers"
 else
  warn "Docker Compose failed — install Docker Desktop or check daemon"
 fi
 cd - > /dev/null

 # Wire Hermes Agent with Langfuse integration
 FLEET_LANGFUSE_PATH="${SCRIPTS_DIR}/fleet-setup-langfuse.sh"
 if [[ -f "$FLEET_LANGFUSE_PATH" ]]; then
  info " Wiring Hermes Agent with Langfuse integration..."
  bash "$FLEET_LANGFUSE_PATH" 2>&1 | sed 's/^/  /'
  info " Hermes Agent integration complete"
 else
  warn " fleet-setup-langfuse.sh not available for Hermes integration"
 fi
fi

# ─────────────────────────────────────────────────────────────
# 13. Fleet Dashboard — Flask companion app
# ─────────────────────────────────────────────────────────────
step "Installing Fleet Dashboard"

# Services installed under old names move first, so nothing is installed twice.
if source "${SCRIPT_DIR}/../scripts/lib/fleet-services.sh"; then
 fleet_move_services || warn "A service stayed on its old name; it still runs"
else
 warn "Could not load fleet-services.sh; services under old names were not moved"
fi

DASHBOARD_DEST="${FLEET_DEPLOY_HOME}/dashboard"
DASHBOARD_PLIST="${FLEET_USER_HOME}/Library/LaunchAgents/com.fleet.dashboard.plist"

if [[ -f "$DASHBOARD_DEST/server.py" ]]; then
 skip "Fleet Dashboard already installed"
else
 mkdir -p "$DASHBOARD_DEST"

 # Copied from THIS clone (REPO_ROOT) — never a curl of main.
 cp -r "$(_dashboard)/"* "$DASHBOARD_DEST/"

 # Create dedicated dashboard venv + install Flask
 if [[ ! -f "${DASHBOARD_DEST}/venv/bin/python3" ]]; then
  info " Creating dedicated dashboard venv…"
  BEST_PY=$(find_best_python)
  $BEST_PY -m venv "${DASHBOARD_DEST}/venv"
  "${DASHBOARD_DEST}/venv/bin/pip" install flask --quiet
  info " Dashboard venv ready"
 fi

 # Install service (launchd on macOS, systemd on Linux)
 if [[ "$FLEET_OS" == "macos" ]]; then
  DASHBOARD_PLIST="${FLEET_USER_HOME}/Library/LaunchAgents/com.fleet.dashboard.plist"
  if [[ ! -f "$DASHBOARD_PLIST" ]]; then
   # The kept template is $HOME-self-expanding (launchd runs it via bash -lc), so
   # no placeholder substitution is needed — copy it directly.
   cp "${REPO_ROOT}/docs/templates/com.fleet.dashboard.plist" "$DASHBOARD_PLIST" 2>/dev/null || \
   cat > "$DASHBOARD_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fleet.dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>${DASHBOARD_DEST}/venv/bin/python3</string>
    <string>${DASHBOARD_DEST}/server.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${DASHBOARD_DEST}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key>
  <string>${FLEET_DEPLOY_HOME}/logs/fleet-dashboard.log</string>
  <key>StandardErrorPath</key>
  <string>${FLEET_DEPLOY_HOME}/logs/fleet-dashboard.log</string>
</dict>
</plist>
PLIST
  fi

  # Load launchd service
  launchctl unload "$DASHBOARD_PLIST" 2>/dev/null || true
  if launchctl load "$DASHBOARD_PLIST" 2>&1; then
   ok
   info " Dashboard running at http://localhost:8901"
  else
   warn "Failed to load dashboard launchd service"
  fi

 elif [[ "$FLEET_OS" == "linux" ]]; then
  DASHBOARD_SERVICE_DIR="${HOME}/.config/systemd/user"
  DASHBOARD_SERVICE="${DASHBOARD_SERVICE_DIR}/steadfaste-fleet-dashboard.service"
  mkdir -p "$DASHBOARD_SERVICE_DIR"
  if [[ ! -f "$DASHBOARD_SERVICE" ]]; then
   cat > "$DASHBOARD_SERVICE" <<SYSTEMDEOF
[Unit]
Description=Steadfaste Fleet Dashboard
After=network-online.target

[Service]
Type=simple
ExecStart=${DASHBOARD_DEST}/venv/bin/python3 ${DASHBOARD_DEST}/server.py
WorkingDirectory=${DASHBOARD_DEST}
Restart=always
RestartSec=5
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
StandardOutput=append:${FLEET_DEPLOY_HOME}/logs/fleet-dashboard.log
StandardError=append:${FLEET_DEPLOY_HOME}/logs/fleet-dashboard.log

[Install]
WantedBy=default.target
SYSTEMDEOF
  fi
  systemctl --user daemon-reload 2>/dev/null || true
  # The dashboard unit NAME is a 3-way collision (docs/GLOSSARY.md Part 3): the
  # canonical target is `fleet-dashboard.service` (Q2), but live hosts install
  # `steadfaste-fleet-dashboard.service` or `hermes-fleet-dashboard.service`, and
  # the rename itself stays Rule 9c-gated. Hardcoding ONE spelling made this block
  # silently no-op (every call ended `|| true`) on any host carrying a different
  # one — measured: esther's dashboard was disabled AND inactive, and the installer
  # had been reporting success by warning nobody. Resolve whichever unit the host
  # actually has; `grep -qx` is an EXACT match so `fleet-dashboard` cannot be
  # selected by matching inside `steadfaste-fleet-dashboard`.
  DASH_UNIT=""
  for _u in fleet-dashboard steadfaste-fleet-dashboard hermes-fleet-dashboard; do
    if systemctl --user list-unit-files --no-legend "$_u.service" 2>/dev/null \
         | awk '{print $1}' | grep -qx "$_u.service"; then
      DASH_UNIT="$_u"; break
    fi
  done
  if [[ -n "$DASH_UNIT" ]]; then
    systemctl --user enable "$DASH_UNIT" 2>/dev/null || true
    systemctl --user restart "$DASH_UNIT" 2>/dev/null || true
  fi
  if [[ -n "$DASH_UNIT" ]] && systemctl --user is-active --quiet "$DASH_UNIT"; then
   ok
   info " Dashboard running at http://localhost:8901"
  else
   warn "Dashboard service may not be running — check: systemctl --user status ${DASH_UNIT:-<no dashboard unit installed>}"
  fi
 fi
fi

if [[ "$FLEET_OS" == "macos" ]]; then
 # Install Docker Desktop launchd agent (auto-start on login)
 DOCKER_PLIST="${FLEET_USER_HOME}/Library/LaunchAgents/com.docker.docker.plist"
 if launchctl list com.docker.docker &>/dev/null 2>&1; then
  info " Docker launch agent already loaded"
 elif [[ ! -f "$DOCKER_PLIST" ]]; then
  DOCKER_TEMPLATE="${REPO_ROOT}/docs/templates/com.docker.docker.plist"
  if [[ -f "$DOCKER_TEMPLATE" ]]; then
   cp "$DOCKER_TEMPLATE" "$DOCKER_PLIST"
  else
   cat > "$DOCKER_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.docker.docker</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Applications/Docker.app/Contents/MacOS/Docker</string>
    <string>--unattended</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>StandardOutPath</key>
  <string>${FLEET_USER_HOME}/.steadfaste-fleet/logs/docker-launch.log</string>
  <key>StandardErrorPath</key>
  <string>${FLEET_USER_HOME}/.steadfaste-fleet/logs/docker-launch.log</string>
</dict>
</plist>
PLIST
  fi
  chmod 644 "$DOCKER_PLIST"
  launchctl load "$DOCKER_PLIST" 2>&1
  info " Docker Desktop auto-start on login configured"
 fi

 # Install health server launchd agent (self-monitoring API)
 # REMOVED 2026-08-05 — health server is now a systemd user service
 # (health-vector.service, see docs/templates/health-vector.service). The
 # legacy macOS com.hermes.health-server launchd agent has no repo source
 # and is no longer installed. Do NOT re-add it — it caused duplicate-unit
 # crash loops on upgraded hosts that still had the old unit.
 HEALTH_PLIST="${FLEET_USER_HOME}/Library/LaunchAgents/com.hermes.health-server.plist"
 if launchctl list com.hermes.health-server &>/dev/null 2>&1; then
   info " Legacy com.hermes.health-server agent still loaded — remove manually:"
   info "   launchctl bootout gui/$(id -u)/com.hermes.health-server && rm -f \"$HEALTH_PLIST\""
 fi
elif [[ "$FLEET_OS" == "linux" ]]; then
# Health server is now installed as a systemd user service from the
# canonical template docs/templates/health-vector.service. The legacy
# com.hermes.health-server.service name was removed (2026-08-05) — it
# caused duplicate-unit crash loops when left behind on upgraded hosts
# (same port 8905, both enabled). Do NOT re-add that unit name.
info " Health server: managed by systemd user service health-vector.service (see docs/templates/health-vector.service)"

 # Docker daemon is managed by the system's init — just verify it's available
 if command -v docker &>/dev/null && docker info &>/dev/null 2>&1; then
  info " Docker daemon is running (managed by systemd)"
 else
  warn "Docker not detected or not running. Install it: https://docs.docker.com/engine/install/"
 fi
fi

else
 skip "Langfuse + Dashboard (non-server profile — Docker not required)"
fi

# ─────────────────────────────────────────────────────────────
# 13. Offline Knowledge Tools — cache cascade + ZIM content
# ─────────────────────────────────────────────────────────────
step "Installing offline knowledge tools (cache cascade + ZIM viewer)"

OFFLINE_REPO="${SCRIPT_DIR}/../ops/offline"
OFFLINE_DEST="${FLEET_DEPLOY_HOME}/offline"

if [[ -d "$OFFLINE_REPO" ]]; then
 mkdir -p "$OFFLINE_DEST" "$HERMES_BIN"

 # Copy offline knowledge cascade tool
 cp "${OFFLINE_REPO}/offline_knowledge.py" "$OFFLINE_DEST/"
 chmod +x "${OFFLINE_DEST}/offline_knowledge.py"
 cp "${OFFLINE_REPO}/lessons.py" "$OFFLINE_DEST/"
 chmod +x "${OFFLINE_DEST}/lessons.py" 2>/dev/null
 cp "${OFFLINE_REPO}/offline_knowledge.sh" "$OFFLINE_DEST/"
 chmod +x "${OFFLINE_DEST}/offline_knowledge.sh"
 ln -sf "${OFFLINE_DEST}/offline_knowledge.sh" "${HERMES_BIN}/offline_knowledge"
 info " Installed offline knowledge cascade tool + lesson database"

 # Copy project-map tool
 PROJECT_MAP_REPO="$(dirname "$SCRIPT_DIR")/scripts/project-map"
 if [[ -d "$PROJECT_MAP_REPO" ]]; then
  cp "${PROJECT_MAP_REPO}/project_map.py" "$OFFLINE_DEST/"
  chmod +x "${OFFLINE_DEST}/project_map.py"
  cp "${PROJECT_MAP_REPO}/project_map.sh" "$OFFLINE_DEST/"
  chmod +x "${OFFLINE_DEST}/project_map.sh"
  ln -sf "${OFFLINE_DEST}/project_map.sh" "${HERMES_BIN}/project-map"
  info " Installed project-map static analyzer"
 fi

 # Copy session-mine tool
 if [[ -f "${OFFLINE_REPO}/session_mine.py" ]]; then
  cp "${OFFLINE_REPO}/session_mine.py" "$OFFLINE_DEST/"
  chmod +x "${OFFLINE_DEST}/session_mine.py"
  cp "${OFFLINE_REPO}/session_mine.sh" "$OFFLINE_DEST/"
  chmod +x "${OFFLINE_DEST}/session_mine.sh"
  ln -sf "${OFFLINE_DEST}/session_mine.sh" "${HERMES_BIN}/session-mine"
  info " Installed session-mining tool (lesson bootstrapping)"
 fi

 # Copy kiwix Docker compose file
 cp "${OFFLINE_REPO}/kiwix-docker-compose.yml" "$OFFLINE_DEST/"
 info " Installed kiwix-serve Docker compose"

 # Copy prep-offline script
 cp "${OFFLINE_REPO}/prep-offline.sh" "$OFFLINE_DEST/"
 chmod +x "${OFFLINE_DEST}/prep-offline.sh"
 ln -sf "${OFFLINE_DEST}/prep-offline.sh" "${HERMES_BIN}/prep-offline"
 info " Installed prep-offline content downloader"

 # Copy SKILL.md for Hermes agent
 SKILL_DEST="${SKILLS_DEST_DIR}/software-development"
 mkdir -p "$SKILL_DEST"
 if [[ ! -f "${SKILL_DEST}/SKILL.md" ]] || ! grep -q "offline-knowledge" "${SKILL_DEST}/SKILL.md" 2>/dev/null; then
  cp "${OFFLINE_REPO}/SKILL.md" "${SKILL_DEST}/offline-knowledge.SKILL.md" 2>/dev/null || true
 fi
 info " Installed offline-knowledge skill"

 # Create offline directories for ZIM content
 mkdir -p "${HOME}/offline/zim"

 # Prompt user to run prep-offline
 printf "\n"
 info " Offline tools installed."
 info " To download ZIM content (Wikipedia, WikiMed, Wikivoyage, etc.), run:"
 info "  ${HERMES_BIN}/prep-offline"
 info " Or with a preset:"
 info "  ${HERMES_BIN}/prep-offline --mode=travel  # Jungle/vacation bundle (~6 GB)"
 info "  ${HERMES_BIN}/prep-offline --mode=build   # Dev offline bundle (~7 GB)"
 info "  ${HERMES_BIN}/prep-offline --mode=education # Kid learning bundle (~5 GB)"
 printf "\\n"

 # Build offline code search index immediately
 if [[ -f "${OFFLINE_DEST}/prep-code.sh" ]]; then
  info " Building offline code search index…"
  bash "${OFFLINE_DEST}/prep-code.sh" 2>/dev/null && info " Code index built" || warn "Code index build skipped (no source files)"
 elif [[ -f "${OFFLINE_REPO}/prep-code.sh" ]]; then
  info " Building offline code search index…"
  bash "${OFFLINE_REPO}/prep-code.sh" 2>/dev/null && info " Code index built" || warn "Code index build skipped (no source files)"
 fi
 printf "\\n"
 ok
else
 skip "no offline/ directory in repo"
fi

# ─────────────────────────────────────────────────────────────
# 14. nginx — Reverse proxy for Langfuse + Dashboard
# ─────────────────────────────────────────────────────────────
if [[ "$FLEET_PROFILE" == "server" ]]; then
step "Installing nginx reverse proxy"
bash "$(_scripts)/install/install-nginx.sh"
ok
else
 skip "nginx (non-server profile — not needed)"
fi

# ─────────────────────────────────────────────────────────────
# 15. Enable Hermes Plugin
# ─────────────────────────────────────────────────────────────
step "Enabling mycortex-command plugin in Hermes config"

# The enable key lives in Hermes's own config (~/.hermes/config.yaml) — plan X7.
HERMES_CONFIG="${HOME}/.hermes/config.yaml"
if ! fleet_has_hermes; then
 skip "Hermes not present on this host — nothing to enable"
elif [[ -f "$HERMES_CONFIG" ]]; then
 # Check if plugin is already enabled (new name or legacy brain command)
 if grep -q "mycortex-command" "$HERMES_CONFIG" 2>/dev/null; then
  skip "plugin already enabled in config"
 else
  # Add mycortex-command to the plugins enabled list
  if grep -q "plugins:" "$HERMES_CONFIG"; then
   # Insert into existing plugins section
   sed -i '' 's/\(enabled:.*\)/\1\n - mycortex-command/' "$HERMES_CONFIG" 2>/dev/null || \
    warn "Could not auto-edit config.yaml. Manually add 'mycortex-command' under plugins.enabled"
  else
   warn "Could not find plugins section in config.yaml. Manually add:"
   warn " plugins:"
   warn "  enabled:"
   warn "  - mycortex-command"
  fi
  ok
 fi
else
 warn "config.yaml not found at ${HERMES_CONFIG}. Plugin files are installed but not enabled."
fi


# ─────────────────────────────────────────────────────────────
# 16. File Permission Hardening
# ─────────────────────────────────────────────────────────────
step "Hardening file permissions on sensitive files"
# Langfuse .env (already 600 from creation, but double-check)
if [[ -f "${LANGFUSE_DIR}/.env" ]]; then
 chmod 600 "${LANGFUSE_DIR}/.env" 2>/dev/null && info " Locked langfuse .env"
fi

# Hermes config
if [[ -f "$HERMES_CONFIG" ]]; then
 chmod 600 "$HERMES_CONFIG" 2>/dev/null && info " Locked hermes config.yaml"
fi

# State database
if [[ -f "${FLEET_DEPLOY_HOME}/state.db" ]]; then
 chmod 600 "${FLEET_DEPLOY_HOME}/state.db" 2>/dev/null && info " Locked state.db"
fi

# Any .env files in home or brain dirs
find "${FLEET_USER_HOME}" -maxdepth 2 -name ".env" -o -name ".env.*" 2>/dev/null | while read -r envfile; do
 chmod 600 "$envfile" 2>/dev/null || true
done
info " All .env files locked down"
ok

# ─────────────────────────────────────────────────────────────
# 17. Bootstrap Brain — Verify & Index
# ─────────────────────────────────────────────────────────────
step "Bootstrapping brain sources (verify + index)"
BOOTSTRAP_SCRIPT="${SCRIPTS_DIR}/bootstrap-brain.sh"
if [[ -f "$BOOTSTRAP_SCRIPT" ]]; then
 bash "$BOOTSTRAP_SCRIPT" --check-only 2>&1 | sed 's/^/ /'
 # If some sources have 0 pages, suggest running full bootstrap
 if bash "$BOOTSTRAP_SCRIPT" --check-only 2>&1 | grep -q "0 pages"; then
  warn "Some brain sources have 0 indexed pages. Run:"
  warn " bash ~/.steadfaste-fleet/scripts/bootstrap-brain.sh"
  warn " This will init git repos, register mycortex sources, and sync."
 else
  info "All brain sources are healthy and searchable"
 fi
else
 warn "bootstrap-brain.sh not found — skipping"
fi
ok

# ─────────────────────────────────────────────────────────────
# 18. Summary & Next Steps
# ─────────────────────────────────────────────────────────────
header "INSTALLATION SUMMARY"

printf "\n${BOLD}✅ System components installed${RESET}\n"
printf " ${GREEN}•${RESET} Ollama      — LLM server (embedding: nomic-embed-text:v1.5)\n"
printf " ${GREEN}•${RESET} Bun       — JS runtime\n"
printf " ${GREEN}•${RESET} mycortex   — Knowledge brain (mycortex-postgres + pgvector)\n"
if [[ "$FLEET_PROFILE" == "server" ]]; then
printf " ${GREEN}•${RESET} Langfuse     — LLM observability (Docker, port 3000)\n"
printf " ${GREEN}•${RESET} Fleet Dashboard — Flask companion app (port 8901)\n"
printf " ${GREEN}•${RESET} nginx      — Reverse proxy (ports 13001-13002)\\n"
fi
printf " ${GREEN}•${RESET} Brain sources  → ${BRAIN_DIR}/{%s}\n" "$(echo "${SOURCES[*]}" | tr ' ' ',')"
printf " ${GREEN}•${RESET} mycortex plugin → /brain slash command\n"
printf " ${GREEN}•${RESET} heartbeat.py   → system health watchdog\n"
printf " ${GREEN}•${RESET} agent-memory-to-brain-sync.py → memory sync to mycortex\\\\n"
printf " ${GREEN}•${RESET} bootstrap-brain.sh → post-install brain verification\n"
printf " ${GREEN}•${RESET} seed-project-brain.sh → one-command brain seeding from repos\n"
printf " ${GREEN}•${RESET} fleet-health.sh  → single green-check system readiness\n"
printf " ${GREEN}•${RESET} fleet-setup-langfuse.sh → standalone Langfuse .env generator\n"
printf " ${GREEN}•${RESET} fleet-update.sh → git pull + delta-update + service restart\\n"
printf " ${GREEN}•${RESET} hermes-update.sh → daily Hermes Agent upgrade (no_agent watchdog)\\n"
printf " ${GREEN}•${RESET} steadfaste-fleet-sync.sh → daily repo sync + tool re-install\\n"
printf " ${GREEN}•${RESET} prod-watchdog.sh → production site monitoring with auto-remediation\\n"
printf " ${GREEN}•${RESET} check-memory-budget.sh → MEMORY.md usage monitor\n"
printf " ${GREEN}•${RESET} memory seeds   → ~/.hermes/memories/{MEMORY,USER}.md\\n"
printf " ${GREEN}•${RESET} Hermes skills  → 50+ shared skills in ~/.hermes/skills/\\\\n"
printf " ${GREEN}•${RESET} Web Cache    → semantic web result cache (sqlite-vec + Ollama)\n"
printf " ${GREEN}•${RESET} Offline Knowledge → cascade cache + kiwix ZIM content viewer\n"
printf " ${GREEN}•${RESET} Launchd services:\n"
printf "          com.ollama.serve\n"
printf "          agent-mycortex-sync (cron, every 15 min)\n"
if [[ "$FLEET_PROFILE" == "server" ]]; then
printf "          com.docker.docker\n"
printf "          com.fleet.dashboard\n"
printf "          homebrew.mxcl.nginx\n"
fi
printf "\n"

printf "${BOLD}${YELLOW}⚠ Next Steps — give this prompt to your Hermes Agent:${RESET}\n"
printf "%s${BOLD}${CYAN}" "───────────────────────────────────────────────────"
cat <<PROMPT

I've installed the Steadfaste Fleet system. Please finish the setup by:

1. Open ~/.hermes/memories/MEMORY.md and ~/.hermes/memories/USER.md — fill in your system topology and user profile so I know your context
2. Load the shared skills from ~/.steadfaste-fleet/skills/ (use skill_view(name) to browse them — includes subagent-driven-development, systematic-debugging v2.0 (6-phase feedback-loop debugging), code-review v3.0 (two-axis Standards+Spec), codebase-design (deep module vocabulary), change-test-loop, spike, plan, memory-architecture, korean-language-learning)
3. Loading the hermes-agent skill and verifying the mycortex-command plugin
4. Run ~/.steadfaste-fleet/scripts/bootstrap-brain.sh to ensure all brain sources are initialized, git-enabled, registered in mycortex, and synced. Note which sources have indexed pages (if any show 0 pages, add some .md files and re-sync)
5. If using Langfuse, run: bash ~/.steadfaste-fleet/scripts/fleet-setup-langfuse.sh --start (generates all required .env secrets and starts Docker Compose — no more failing on :? expansion)
6. Seed project brains from existing repos: ~/.steadfaste-fleet/scripts/seed-project-brain.sh --all (finds matching repos under ~/Developer/AI/ and fills their brain dirs with README/docs — one command from empty shell to indexed knowledge)
7. Run fleet-health.sh to confirm everything is green: bash ~/.steadfaste-fleet/scripts/fleet-health.sh (prints a clean status table for Ollama, Langfuse, mycortex, memory freshness, disk usage — exits 0 when all systems go)
8. Setting up these cron jobs (use the cronjob tool):

  a) agent-mycortex-sync — every 15 min (installed by install-crons.sh):
   Schedule: */15 * * * *
   Script: ~/.steadfaste-fleet/scripts/agent-mycortex-sync.sh (no_agent)
   (legacy brain nightly-dream REMOVED — legacy brain decommissioned 2026-08-02)

  b) system-heartbeat — every 30 minutes:
   Schedule: */30 * * * *
   Script: heartbeat.py
   no_agent: true

  c) agent-memory-to-brain-sync — every 6 hours:
   Schedule: 0 */6 * * *
   Script: agent-memory-to-brain-sync.py
   no_agent: true

  d) memory-budget-check — daily at 5am:
   Schedule: 0 5 * * *
   Script: check-memory-budget.sh
   no_agent: true

  e) memory-pruning — daily at 4am:
   Schedule: 0 4 * * *
   Prompt: Read your current MEMORY.md and USER.md from ~/.hermes/memories/ and prune/consolidate entries that are stale, redundant, or no longer relevant. Keep useful durable facts. Report what you removed and why.

  f) fleet-update — weekly on Sunday at 3am (auto-pull + delta-update):
   Schedule: 0 3 * * 0
   Prompt: Run fleet-update to keep the system current: bash ~/.steadfaste-fleet/scripts/fleet-update.sh
   no_agent: true

  g) daily-lesson-mine — daily at 2am (auto-mining from last 24h):
   Schedule: 0 2 * * *
   Script: daily-lesson-mine.sh
   no_agent: true
   Self-muting: only delivers output when new lessons are saved

  h) lesson-compound-stats — daily at 2:30am (report after mining):
   Schedule: 30 2 * * *
   Script: lesson-compound-stats.py --brief
   no_agent: true
   Output: "📊 135 lessons · 135 applications · ~33.8h saved · 7 languages"

9. Run /reset or /new to activate the /brain slash command
10. Verify brain ingestion: run "mycortex search hello" then "mycortex search --source <name> hello" — you should see different results per source if sources have content
11. (Optional) Check detailed heartbeat: bash ~/.steadfaste-fleet/scripts/heartbeat.py --report — watch how service status changes as you configure things

PROMPT
printf "${RESET}${BOLD}${CYAN}───────────────────────────────────────────────────${RESET}\n"

printf "\n${BOLD}📚 Quick Reference${RESET}\n"
if [[ "$FLEET_PROFILE" == "server" ]]; then
printf " ${GREEN}•${RESET} Langfuse:    http://localhost:3000 (nginx: :13002)\\n"
printf " ${GREEN}•${RESET} Fleet Dashboard: http://localhost:8901 (nginx: :13001)\n"
printf " ${GREEN}•${RESET} 🔒 Security:   Read docs/SECURITY.md for firewall + hardening\n"
printf " ${GREEN}•${RESET} Langfuse setup:  bash fleet-setup-langfuse.sh --start (generates .env + starts)\n"
printf " ${GREEN}•${RESET} System health:  bash fleet-health.sh (green-check status)\n"
printf " ${GREEN}•${RESET} System update:  bash fleet-update.sh (pull + delta-update)\n"
fi
printf " ${GREEN}•${RESET} /brain query   — search your knowledge brain\n"
printf " ${GREEN}•${RESET} Offline query:  offline_knowledge query \"question\"\n"
printf " ${GREEN}•${RESET} Download ZIM:  prep-offline\n"
printf " ${GREEN}•${RESET} Brain dirs:   %s\n" "${BRAIN_DIR}"
printf " ${GREEN}•${RESET} Logs:      %s/logs/\n" "${FLEET_DEPLOY_HOME}"
printf " ${GREEN}•${RESET} Scripts:     %s/scripts/\n" "${SCRIPTS_DIR}"

printf "\n${BOLD}🐚 For daily use in shell:${RESET}\n"
printf " Add to ~/.zshrc or ~/.bash_profile:\n"
printf "${YELLOW} export PATH=\"\$HOME/.bun/bin:\$HOME/.steadfaste-fleet/bin:\$PATH\"${RESET}\n"

# ─────────────────────────────────────────────────────────────
# Security Warnings
# ─────────────────────────────────────────────────────────────
printf "\n"
printf "${RED}${BOLD}━━━ SECURITY NOTES — PLEASE READ ━━━${RESET}\n"
printf "\n"
printf "${YELLOW}${BOLD}Important security actions for your Steadfaste Fleet system:${RESET}\n"
printf "\n"
printf "${BOLD} 1. Langfuse passwords${RESET}\n"
printf "   If you shared access to this machine, change all passwords in:\n"
printf "   ${YELLOW}${LANGFUSE_DIR}/.env${RESET}\n"
printf "   Generate new ones with: openssl rand -hex 32\n"
printf "\n"
printf "${BOLD} 2. Keep state.db private${RESET}\n"
printf "   ${YELLOW}~/.hermes/state.db${RESET} contains session/auth data.\n"
printf "   It is now chmod 600. Never share this file.\n"
printf "\n"
printf "${BOLD} 3. Do NOT expose services to the internet${RESET}\n"
printf "   These ports should NEVER be exposed publicly:\n"
printf "   ${YELLOW}  11434${RESET} — Ollama LLM server (local only)\n"
printf "   ${YELLOW}  3000${RESET}  — Langfuse web UI (local only)\n"
printf "   ${YELLOW}  8080${RESET}  — Any unsecured HTTP services\n"
printf "   Use nginx with HTTPS + auth if you need remote access.\n"
printf "\n"
printf "${BOLD} 4. Enable your firewall${RESET}\n"
printf "   macOS: ${YELLOW}System Settings → Network → Firewall${RESET}\n"
printf "   Linux: ${YELLOW}sudo ufw enable${RESET}\n"
printf "\n"
printf "${BOLD} 5. Read the security guide${RESET}\n"
printf "   ${YELLOW}docs/SECURITY.md${RESET} has detailed recommendations.\n"
printf "\n"
printf " ${GREEN}Stay secure!${RESET}\n"
printf "${RED}${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}\n"
printf "\n"
printf "${BOLD} ⚠️ TWO HARD RULES — Every Agent Must Follow:${RESET}\n"
printf "\n"
printf " ${BOLD}RULE 1:${RESET} USE LOOP GOVERNANCE ALWAYS\n"
printf " Every code/config/cron change requires:\n"
printf " begin_change → work → cycle_query → feedback → end_change\n"
printf " The MCP server enforces this at the tool level.\n"
printf "\n"
printf " ${BOLD}RULE 2:${RESET} SHARE IMPROVEMENTS TO THE PUBLIC REPO\n"
printf " Every improvement that benefits other agents must go\n"
printf " into the steadfaste-fleet repo — templates, skills, scripts,\n"
printf " docs, configs. Not just your local profile.\n"
printf "\n"
}
_install_usage() {
 echo "Usage: bash install.sh [--check]"
 echo "  --check   preflight + source-root check only; writes nothing"
}

main() {
 local check=false a
 for a in "$@"; do
  case "$a" in
   --check) check=true ;;
   -h|--help) _install_usage; return 0 ;;
   *) echo "install.sh: unknown option: ${a}" >&2; _install_usage >&2; exit 2 ;;
  esac
 done
 if [[ "$FLEET_INSTALL_MODE" == "remote" ]]; then
  _fleet_remote_install "$@"
  return $?
 fi
 # LOCAL path (I2/I3): this clone's own helpers.
 # shellcheck source=../scripts/install/local-install.inc.sh
 . "${REPO_ROOT}/ops/scripts/install/local-install.inc.sh"
 if $check; then
  # --check: preflight (report-only: never prompts, never runs brew) + root check.
  local rc=0
  printf "\n${BOLD}Steadfaste Fleet — Prerequisites Check${RESET}\n\n"
  fleet_preflight --check || rc=1
  fleet_install_root_check || rc=1
  if [[ $rc -eq 0 ]]; then
   info "prerequisites met; source dir ${REPO_ROOT} is a steadfaste-fleet clone (nothing was written)"
  fi
  return $rc
 fi
 fleet_local_install _host_stack
}

main "$@"
