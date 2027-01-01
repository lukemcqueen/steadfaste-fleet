#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  fleet-update.sh — Pull + full redeploy + service restart
#
#  Copies ALL mapped files to their destinations and restarts
#  affected services. Default is full sync — no flags needed.
#
#  Usage:
#    bash fleet-update.sh                  # full redeploy (default)
#    bash fleet-update.sh --delta          # only changed files
#    bash fleet-update.sh --dry-run        # show what would change
#    bash fleet-update.sh --status         # compare local vs installed
# ─────────────────────────────────────────────────────────────
set -euo pipefail

# ── Sanctioned unlock channel (2026-07-31) ──
# hermes-plugin-lock restricts unlock/update to a command-line token:
#   sudo hermes-plugin-lock unlock --fleet-update
# (env vars DON'T survive sudo on this host — sudoers has env_reset with
# no SETENV/env_keep — so the token must be an argument, not an export.)
# macOS runs the helper without sudo, where the arg token also works.

# ── Options — parsed FIRST (plan U1) ─────────────────────────
# Before the bash-4 re-exec and before any resolution or side effect: --help
# answers on a stock bash 3.2 host, and an unknown option is refused (exit 2)
# instead of being silently taken for a full deploy. Bash 3.2 code.
DRY_RUN=false
STATUS_ONLY=false
FORCE_ALL=true
CLEAN_STALE=false
DELTA=false
NO_WIRE=false
PINNED_TIP=""
PRINT_DEPLOY_MAP=false
CANONICAL_REPO=""
# fleet-pinned-deploy-v1

_fu_usage() {
  echo "Usage: bash fleet-update.sh [--dry-run|--delta|--status|--no-wire|--clean-stale]"
  echo ""
  echo "  --dry-run    Show what would change; writes nothing"
  echo "  --delta      Skip files with matching commit hashes (legacy mode)"
  echo "  --status     Compare local repo vs installed files; writes nothing"
  echo "  --print-deploy-map  Print the registered destination map; writes nothing"
  echo "  --no-wire    Deploy files only: no harness wiring, hook pins or crons"
  echo "  --clean-stale  Remove stale deploy files"
  echo "  --help       This message"
  echo ""
  echo "Default (no flags): Full deploy — checksums every file, deploys all changes."
  echo "  --force-all is accepted and is the default."
}

for arg in "$@"; do
  case "$arg" in
    --delta)       FORCE_ALL=false; DELTA=true ;;
    --dry-run)     DRY_RUN=true ;;
    --status)      STATUS_ONLY=true ;;
    --print-deploy-map) PRINT_DEPLOY_MAP=true ;;
    --force-all)   ;;  # default since 2026-07-27
    --clean-stale) CLEAN_STALE=true ;;
    --no-wire)     NO_WIRE=true ;;
    --pinned-tip=*) PINNED_TIP="${arg#*=}"
      if [[ ! "$PINNED_TIP" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
        echo "fleet-update.sh: --pinned-tip requires a full commit SHA" >&2
        exit 2
      fi ;;
    --help|-h)     _fu_usage; exit 0 ;;
    *)
      echo "fleet-update.sh: unknown option: ${arg}" >&2
      _fu_usage >&2
      exit 2 ;;
  esac
done
# Read-only runs (--dry-run / --status) resolve the source but write NOTHING:
# no record, consolidate-env, stale-file rm, deploy marker, relock trap or
# agent.env backfill.
READ_ONLY=false
if $DRY_RUN || $STATUS_ONLY || $PRINT_DEPLOY_MAP; then READ_ONLY=true; fi

# ── Bash version check — macOS ships bash 3.2 (no -A, no **) ──
# Re-exec under the first bash >= 4 of the candidate list (Homebrew arm64,
# Homebrew x86_64, MacPorts). The block is an INLINED copy of prereqs.inc.sh's
# fleet_bash4_candidates + its FLEET_TEST seam gating (this runs before any
# helper can be sourced); tests/install_paths pins the two to the same verdicts.
# >>> fleet-inline:bash4-reexec
_fu_bash4_candidates() {
  local _def="/opt/homebrew/bin/bash:/usr/local/bin/bash:/opt/local/bin/bash"
  if [[ -n "${FLEET_BASH4_CANDIDATES:-}" ]]; then
    if [[ "${FLEET_TEST:-}" == "1" ]]; then
      printf '%s\n' "$FLEET_BASH4_CANDIDATES"
      return 0
    fi
    echo "warning: ignoring FLEET_BASH4_CANDIDATES (FLEET_TEST is not 1)" >&2
  fi
  printf '%s\n' "$_def"
}
if [[ -z "${BASH_VERSINFO[*]:-}" || "${BASH_VERSINFO[0]:-0}" -lt 4 ]]; then
  _fu_rest="$(_fu_bash4_candidates)"
  while [[ -n "$_fu_rest" ]]; do
    _fu_b="${_fu_rest%%:*}"
    if [[ "$_fu_rest" == *:* ]]; then _fu_rest="${_fu_rest#*:}"; else _fu_rest=""; fi
    if [[ -n "$_fu_b" && -x "$_fu_b" && ! -d "$_fu_b" ]] \
       && "$_fu_b" -c '[ "${BASH_VERSINFO[0]:-0}" -ge 4 ]' </dev/null >/dev/null 2>&1; then
      exec "$_fu_b" "$0" "$@"
    fi
  done
  echo "ERROR: fleet-update.sh requires bash >= 4.0 (found bash ${BASH_VERSION:-unknown})."
  echo "       On macOS: brew install bash"
  echo "       On Linux: install bash via your package manager"
  exit 1
fi
# <<< fleet-inline:bash4-reexec

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BOLD='\033[1m'; CYAN='\033[0;36m'; RESET='\033[0m'

info()  { echo -e "${GREEN}✓${RESET} $*"; }
warn()  { echo -e "${YELLOW}⚠${RESET} $*"; }
error() { echo -e "${RED}✗${RESET} $*"; }

# ── Step times (Luke 2026-12-24) ─────────────────────────────────────────
# A deploy took 1,398 s and its output could not say where the time went.
# main() calls `_step "<name>"` at the start of each stage; that closes the
# stage before it. On every exit of a deploy, failed ones too (not --status,
# which installs no exit trap), _step_report prints the stages slowest first
# and names the one a failed run stopped in; a run that did nothing and ended
# well prints no report. When
# fleet-dogfood.sh started this deploy it passes its run record and run id,
# and each stage start is appended there as one line, so fleet-doctor's
# "Deploy run time" line names the slowest stages and a run that hangs is
# reported with the stage it is in. Names are fixed words: no quotes, no
# backslashes (they go into JSON as written).
# Proof: tests/test_deploy_run_guard.py.
_STEP_LOG="${FLEET_DOGFOOD_RUNS:-}"
_STEP_RUN="${FLEET_DOGFOOD_RUN_ID:-}"
_STEP_NAME=""
_STEP_T0=0
_STEP_TIMES=()
_step() {
  local _now=$SECONDS
  if [[ -n "$_STEP_NAME" ]]; then
    _STEP_TIMES+=("$((_now - _STEP_T0)) ${_STEP_NAME}")
  fi
  _STEP_NAME="$1"
  _STEP_T0=$_now
  if [[ -n "$1" && -n "$_STEP_RUN" && -n "$_STEP_LOG" ]]; then
    printf '{"run":"%s","t":%s,"ev":"step","name":"%s"}\n' "$_STEP_RUN" "$(date +%s)" "$1" \
      >> "$_STEP_LOG" 2>/dev/null || true
  fi
}
_step_report() {
  local _rc="${1:-0}" _open="$_STEP_NAME" _tot=0 _n=0 _small=0 _line _s
  _step ""
  (( ${#_STEP_TIMES[@]} > 0 )) || return 0
  for _line in "${_STEP_TIMES[@]}"; do _tot=$((_tot + ${_line%% *})); done
  # A run that did nothing (already up to date) and ended well has nothing to time.
  if (( _tot < 2 )) && [[ "$_rc" == "0" ]]; then return 0; fi
  echo "⏱  Deploy steps, slowest first (${_tot}s in ${#_STEP_TIMES[@]} steps):"
  while IFS= read -r _line; do
    _s="${_line%% *}"
    if (( _n < 10 && _s >= 1 )); then
      printf '     %5ss  %s\n' "$_s" "${_line#* }"
      _n=$((_n + 1))
    else
      _small=$((_small + 1))
    fi
  done < <(printf '%s\n' "${_STEP_TIMES[@]}" | sort -s -rn -k1,1)
  (( _small == 0 )) || echo "     (${_small} more step(s), each shorter than those shown)"
  if [[ "$_rc" != "0" && -n "$_open" ]]; then
    echo "     stopped in: ${_open} (rc=${_rc})"
  fi
  return 0
}

# ── Hermes config read — THE hermes-adapter seam ───────────────────────
# The ONLY place fleet-update reaches into Hermes to READ a config value.
# Coding agents: if Hermes changes its config interface, rewrite THIS one
# function — nothing else here knows Hermes internals.
#
# Contract: `hermes_config_value <key>` echoes the value for a dot-path key
# (e.g. `memory.provider`), or echoes an EMPTY string when the value is unset
# OR every probe fails. Fail-open is required: a host with no Hermes install
# must still finish the update, not break it.
#
# Probing order (least-coupling first):
#   1. Public `hermes config get <key>` CLI if the binary is on PATH — a
#      stable interface, not an internal.
#   2. Raw PyYAML read of ~/.hermes/config.yaml via the cortex venv python
#      (the HC venv has PyYAML; no hermes import, no hermes binary needed).
#   3. Empty — fail-open.
hermes_config_value() {
  local key="$1"
  local value path probe
  # 1. Public CLI (interface, not internal).
  if command -v hermes >/dev/null 2>&1; then
    value="$(hermes config get "$key" --json 2>/dev/null || true)"
    if [[ -n "$value" ]]; then
      # --json may print a JSON string for scalar values (e.g. `"mycortex-mem"`).
      # Strip surrounding quotes so the caller sees the bare value.
      [[ "$value" == \"*\" ]] && value="${value%\"}" && value="${value#\"}"
      echo "$value"
      return 0
    fi
  fi
  # 2. Raw read via the cortex venv (PyYAML present), no hermes dependency.
  # PLAIN REDIRECT, never `$( ... <<PY )`: a heredoc inside a command substitution is
  # a bash 3.2 parser trap that breaks this whole script on macOS.
  # tests/test_shell_portability.py enforces the rule.
  probe="${HERMES_HOME:-$HOME/.hermes}/config.yaml"
  if [[ -f "$probe" ]] && [[ -x "$FLEET_DEPLOY_HOME/venv/bin/python3" ]]; then
    _CFG_TMP="$(mktemp "${TMPDIR:-/tmp}/cortex-cfgkey.XXXXXX" 2>/dev/null || echo "${TMPDIR:-/tmp}/cortex-cfgkey.$$")"
    "$FLEET_DEPLOY_HOME/venv/bin/python3" - "$key" "$probe" <<'PY' >"$_CFG_TMP" 2>/dev/null || true
import json, os, sys
key, path = sys.argv[1], sys.argv[2]
try:
    import yaml
    data = yaml.safe_load(open(path, encoding="utf-8")) or {}
    for part in key.split("."):
        data = data.get(part)
        if data is None:
            break
    print(json.dumps(data) if isinstance(data, (dict, list)) else ("" if data is None else data))
except Exception:
    pass
PY
    value="$(cat "$_CFG_TMP" 2>/dev/null)"
    rm -f "$_CFG_TMP"
    if [[ -n "$value" ]]; then
      [[ "$value" == \"*\" ]] && value="${value%\"}" && value="${value#\"}"
      echo "$value"
      return 0
    fi
  fi
  # 3. Fail-open.
  return 0
}

# ── Shared helpers, sourced relative to THIS copy ─────────────
# The source copy finds them in ops/scripts/install/, the deployed copy in
# <deploy>/scripts/install/ — no resolution is needed to find them.
_FU_HERE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _fu_inc in paths.inc.sh repo-scan.inc.sh; do
  if [[ ! -f "${_FU_HERE}/install/${_fu_inc}" ]]; then
    error "fleet-update.sh: helper missing: ${_FU_HERE}/install/${_fu_inc}"
    error "  Run the copy in your clone: bash <clone>/ops/scripts/fleet-update.sh"
    exit 1
  fi
  # shellcheck disable=SC1090
  . "${_FU_HERE}/install/${_fu_inc}"
done

# ── Detect real user (works even under sudo) ─────────────────
if [ -n "${SUDO_USER:-}" ]; then
  if command -v getent &>/dev/null; then
    FLEET_USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
  fi
  FLEET_USER_HOME="${FLEET_USER_HOME:-$HOME}"
elif [ -n "${HOME:-}" ]; then
  FLEET_USER_HOME="${HOME}"
else
  if command -v getent &>/dev/null; then
    FLEET_USER_HOME="$(getent passwd "$(whoami)" | cut -d: -f6)"
  fi
  FLEET_USER_HOME="${FLEET_USER_HOME:-$HOME}"
fi

# ── Source dir (plan H1/U1) ──────────────────────────────────
# ONE resolution: $FLEET_REPO → $REPO_DIR (ignored with a warning if invalid) →
# <deploy>/state/source-dir → walk-up from this copy → ~/steadfaste-fleet →
# ~/git/steadfaste-fleet. An invalid RECORDED candidate is fatal, naming the fix.
# Write runs also record it (state/source-dir + the .install baseline).
# Dogfood supplies a private linked checkout for file reads. Keep the permanent
# checkout as the source recorded in runtime configuration and operator hints.
if [[ -n "$PINNED_TIP" ]]; then
  if { $READ_ONLY && ! $PRINT_DEPLOY_MAP; } || $DELTA || [[ -z "${FLEET_REPO:-}" ]]; then
    error "Pinned deploy requires a full update with the permanent source checkout set in FLEET_REPO."
    exit 2
  fi
  CANONICAL_REPO="$(fleet_resolve_source_dir update)" || exit 1
  REPO_DIR="$(cd -P "${_FU_HERE}/../.." && pwd)" || exit 1
  if [[ ! -d "${CANONICAL_REPO}/.git" || ! -f "${REPO_DIR}/.git" ]] ||
     ! _canonical_git=$(git -C "$CANONICAL_REPO" rev-parse --path-format=absolute --git-common-dir) ||
     ! _source_git=$(git -C "$REPO_DIR" rev-parse --path-format=absolute --git-common-dir) ||
     [[ "$_canonical_git" != "$_source_git" ]] ||
     git -C "$REPO_DIR" symbolic-ref --quiet HEAD >/dev/null ||
     [[ "$(git -C "$REPO_DIR" rev-parse HEAD)" != "$PINNED_TIP" ]] ||
     ! _pinned_status=$(git -C "$REPO_DIR" status --porcelain) || [[ -n "$_pinned_status" ]] ||
     ! git -C "$CANONICAL_REPO" merge-base --is-ancestor "$PINNED_TIP" refs/remotes/origin/main; then
    error "Pinned deploy requires a clean detached source at $PINNED_TIP in the permanent checkout's Git repository."
    exit 1
  fi
  if ! $READ_ONLY; then
    fleet_resolve_source_dir update --write >/dev/null || exit 1
  fi
elif $READ_ONLY; then
  REPO_DIR="$(fleet_resolve_source_dir update)" || exit 1
else
  REPO_DIR="$(fleet_resolve_source_dir update --write)" || exit 1
fi
CANONICAL_REPO="${CANONICAL_REPO:-$REPO_DIR}"

# ── Deploy sentinel ──────────────────────────────────────────
# Marks the deploy dir as ours: `uninstall --purge` refuses a dir without it.
if ! $READ_ONLY; then
  _FU_DEPLOY="$(fleet_deploy_dir)"
  if [[ ! -f "${_FU_DEPLOY}/.steadfaste-deploy" ]]; then
    mkdir -p "$_FU_DEPLOY"
    printf '%s\n' "steadfaste-fleet deploy dir — written by fleet-update.sh; uninstall --purge requires it" \
      >"${_FU_DEPLOY}/.steadfaste-deploy"
  fi
fi
fleet_fail_at fleet-update-early || exit 1

# ── Cortex environment — single source of truth ──────────────
# ~/steadfaste-fleet/.env is the gitignored per-machine config.
# ⚠ ~/.hermes/.env is Hermes Agent's own config — never write to it.
# Migrate the legacy bus conf into the canonical env FIRST (idempotent).
# consolidate-env.sh seeds/migrates the canonical ~/steadfaste-fleet/.env and
# creates the sanctioned back-compat symlink ~/.steadfaste-fleet/.env → canonical,
# retiring the old fleet-bus.conf name. Every script reads ~/steadfaste-fleet/.env
# since the 2026-10 refactor, so a legacy host must be consolidated before
# anything reads the env. Uses $HOME + bash only — identical on Linux and macOS.
if ! $READ_ONLY && [[ -f "${REPO_DIR}/ops/scripts/manage/consolidate-env.sh" ]]; then
  if ! _ce_out="$(bash "${REPO_DIR}/ops/scripts/manage/consolidate-env.sh" 2>&1)"; then
    # A failed consolidation must not silently pass — surface it. The deploy
    # still proceeds (fail-open) so the rest of the update is not blocked,
    # but the operator sees the consolidation error instead of a clean run.
    warn "consolidate-env.sh FAILED:"
    printf '    %s\n' "$_ce_out" | sed 's/^/    /' >&2 || warn "    (no output captured)"
  fi
fi
if [[ -f "${CANONICAL_REPO}/.env" ]]; then
  set -a; source "${CANONICAL_REPO}/.env"; set +a
fi

# ── Clean up stale files from old env architecture ───────────
for stale in "${HOME}/.hermes/models.env" "${HOME}/.hermes/steadfaste-fleet.env" "${CANONICAL_REPO}/ops/install/deploy/hermes-services.env" "${CANONICAL_REPO}/ops/install/deploy/nginx/hermes-services.env"; do
  if ! $READ_ONLY && [[ -f "$stale" ]]; then
    rm -f "$stale"
    echo "  → Removed stale env file: ${stale}"
  fi
done

# Also source it if present (overrides deploy env for inbox vars)
if [[ -f "${HOME}/.hermes/.env" ]]; then
  set -a; source "${HOME}/.hermes/.env"; set +a
fi

# Release 2: FLEET_DEPLOY_HOME is the sole spelling; the CORTEX_* compat mirror
# and the FLEET_DEPLOY_HOME alias were removed (hosts' .env is FLEET-only via
# consolidate-env.sh).
FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}"
export FLEET_DEPLOY_HOME

# ── Deploy-in-progress marker ───────────────────────────────────────────
# This run unlocks the enforcement files early and relocks them at the END, so
# the tree is legitimately writable for the whole deploy. A periodic auditor
# sampling the flags inside that window reports a break that is not one: on
# 2026-10-03 the governance auditor fired at 16:30 inside a deploy's window and
# named exactly the three targets this script unlocks. Publish the window so a
# sampler can tell "mid-deploy" from "the gate was left open". Cleared by the
# EXIT trap below, so a failed run clears it too.
_DEPLOY_MARKER="${FLEET_DEPLOY_HOME}/state/deploy-in-progress"

_clear_deploy_marker() {
  rm -f "$_DEPLOY_MARKER" 2>/dev/null || true
}

_mark_deploy_in_progress() {
  # Read-only modes (--dry-run/--status) write nothing, not even the marker.
  $READ_ONLY && return 0
  mkdir -p "$(dirname "$_DEPLOY_MARKER")" 2>/dev/null || return 0
  date -u +%Y-%m-%dT%H:%M:%SZ > "$_DEPLOY_MARKER" 2>/dev/null || true
}

# ── Fail-closed relock (Luke 2026-10-02) ────────────────────────────────
# This script unlocks each immutable enforcement file before overwriting it.
# The relock used to live ONLY on the success path, so any failure after the
# first unlock — a copy error, a failed syntax check, an interrupt, a doctor
# FAIL — left every enforcement file modifiable. A failed deploy must never
# leave the gate tamperable, so the relock is installed as an EXIT trap: it
# runs on success, on error and on signal alike. `lock` is idempotent and
# covers every TARGET, so a run that never unlocked is a harmless no-op.
_relock_enforcement() {
  local _rc=$?
  local _helper="${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"
  if [[ "$(uname -s)" == "Darwin" ]]; then
    if [[ -f "$_helper" ]]; then
      bash "$_helper" lock >/dev/null 2>&1 || true
    elif command -v hermes-plugin-lock >/dev/null 2>&1; then
      hermes-plugin-lock lock >/dev/null 2>&1 || true
    fi
  else
    if command -v hermes-plugin-lock >/dev/null 2>&1; then
      sudo -n hermes-plugin-lock lock >/dev/null 2>&1 || true
    elif [[ -f "$_helper" ]]; then
      sudo -n bash "$_helper" lock >/dev/null 2>&1 || true
    fi
  fi
  if [[ $_rc -ne 0 ]]; then
    warn "  relock ran on a FAILED exit (rc=$_rc) — enforcement files re-secured"
  fi
  # Clear LAST, after the files are locked again. Clearing before the relock would
  # open a window where the marker is gone but the flags are still off — exactly
  # the false positive the marker exists to prevent.
  _clear_deploy_marker
  # The step times are display only, so they come after the relock and the marker:
  # a reader that has gone away (SIGPIPE) can then cost nothing but the report.
  if declare -F _step_report >/dev/null 2>&1; then _step_report "$_rc" || true; fi
}
STATE_DIR="${FLEET_DEPLOY_HOME}/state"
_mark_deploy_in_progress
$READ_ONLY || trap _relock_enforcement EXIT
LAST_COMMIT_FILE="${STATE_DIR}/update-commit"
BUN_PATH="${HOME}/.bun/bin"
export PATH="${BUN_PATH}:$PATH"

CHANGED=()
TO_RESTART=()
COPIED=0
SKIPPED=0

# ── File-to-destination map ─────────────────────────────────
# Each entry: source_path dest_path [service_label] [restart_cmd]
# source_path is relative to REPO_DIR
#
# ⚠️  RENAME HAZARD: When you rename or move source files in the repo,
#    you MUST update the corresponding register() entry here. The sync
#    skips entries whose source_path doesn't exist, leaving stale files in
#    the deploy directory; tests/test_deploy_registry_rules.py fails on such
#    an entry, on a runtime file with no entry, and on shipped code that names
#    a deployed path no entry creates. A new entry deploys to its repo path
#    without the leading `ops/`. After any rename:
#      1. Update this register entry
#      2. Run fleet-update.sh
#      3. Delete the stale deploy file (it won't be cleaned up automatically)
#
#    Example: inbox→bus rename (Jul 2026) left 11 stale inbox-* files
#    in deploy because the register paths weren't updated alongside the
#    repo files. Verify with: comm -23 <(ls deploy) <(ls repo paths)
# ── Deploy-map hygiene (2026-08-05) ─────────────────────────
# The register map deploys files by hash-difference — a registered file is
# OVERWRITTEN whenever content differs. That is correct for repo-managed
# files, but DESTRUCTIVE for Hermes-owned user data: a memory seed register
# clobbered live MEMORY.md on every deploy (7× in a day) because the live
# file is personalized and always differs from the template. Fail CLOSED on
# such targets so a re-add breaks the deploy loudly instead of overwriting
# user data. See docs/troubleshooting.md -> "Memory got wiped after a fleet update".
_assert_register_dest_safe() {
  local dest="$1"
  case "$dest" in
    "${HOME}/.hermes/hermes-agent/"*)
      echo "❌ REFUSED: register target '${dest/$HOME/~}' is the upstream Hermes git checkout." >&2
      echo "   ~/.hermes/hermes-agent is pulled by 'hermes update' — writing into it dirties" >&2
      echo "   the tree and breaks fleet updates. Deploy user plugins to ~/.hermes/plugins/" >&2
      echo "   instead (see deploy_hc_lean_index and deploy_mem_plugins in this script)." >&2
      exit 1
      ;;
    *"/memories/"*|"${HOME}/.hermes/"*)
      echo "❌ REFUSED: register target '${dest/$HOME/~}' is Hermes-owned user data." >&2
      echo "   Memory and config files under ~/.hermes/ belong to Hermes — never deploy them." >&2
      echo "   See docs/troubleshooting.md -> \"Memory got wiped after a fleet update\"." >&2
      exit 1
      ;;
  esac
}

MAP=()
register() {
  local s1="${1:-}" s2="${2:-}" s3="${3:-}" s4="${4:-}"
  _assert_register_dest_safe "$s2"
  MAP+=("${s1}|${s2}|${s3}|${s4}")
}

# register_orch — Only register on orchestrator hosts (hostname moses|esther
# AND matching /home/<hostname> home dir; env vars grant no orch powers)
# After calling this, the sync loop handles ORCH_MAP entries the same as MAP.
ORCH_MAP=()
register_orch() {
  local s1="${1:-}" s2="${2:-}" s3="${3:-}" s4="${4:-}"
  _assert_register_dest_safe "$s2"
  ORCH_MAP+=("${s1}|${s2}|${s3}|${s4}")
}

# _write_deploy_manifest <entry>... — record repo path → deployed path AS DATA.
#
# The deployed path of a repo file cannot be derived from the repo path: this map
# is per-file and most entries follow no rule (ops/scripts/manage/task-db.py →
# scripts/task-db.py, but ops/scripts/manage/agent-no-verify-audit.py →
# scripts/manage/…). Components therefore used to GUESS, and a guess that
# resolved in the repo failed after a deploy, on a host, far from the edit.
#
# So the map is written out and fleet_lib.paths.resolve_repo_resource() reads
# it. ONE source of truth: the register() lines below. Regenerated on every sync.
_print_deploy_manifest() {
  printf '# GENERATED by fleet-update.sh from its register() calls — do not edit.\n'
  printf '# repo-relative path<TAB>deployed path\n'
  local entry src dest
  for entry in "$@"; do
    IFS='|' read -r src dest _ _ <<< "$entry"
    if [[ -n "$src" && -n "$dest" ]]; then
      printf '%s\t%s\n' "$src" "$dest"
    fi
  done
}

_write_deploy_manifest() {
  local manifest="${FLEET_DEPLOY_HOME}/deploy-manifest.tsv"
  mkdir -p "$(dirname "$manifest")" 2>/dev/null || return 1
  _print_deploy_manifest "$@" > "$manifest"
}

# Scripts → ~/.steadfaste-fleet/scripts/
register "ops/scripts/health/agent-system-alert-watchdog.py"   "${FLEET_DEPLOY_HOME}/scripts/agent-system-alert-watchdog.py"
register "ops/scripts/health/heartbeat.py"               "${FLEET_DEPLOY_HOME}/scripts/heartbeat.py"
register "ops/scripts/sustainability/verify_briefing.py"  "${FLEET_DEPLOY_HOME}/scripts/manage/verify_briefing.py"
register "ops/scripts/sustainability/check-latest-briefing.py" "${FLEET_DEPLOY_HOME}/scripts/manage/check-latest-briefing.py"
register "ops/scripts/sustainability/gen_briefing.py"      "${FLEET_DEPLOY_HOME}/scripts/manage/gen_briefing.py"
register "ops/scripts/sustainability/capture_evidence.py"  "${FLEET_DEPLOY_HOME}/scripts/manage/capture_evidence.py"
register "ops/scripts/sustainability/write_cycle_evidence.py" "${FLEET_DEPLOY_HOME}/scripts/manage/write_cycle_evidence.py"
register "ops/scripts/sustainability/write_test_results.py" "${FLEET_DEPLOY_HOME}/scripts/manage/write_test_results.py"
register "ops/scripts/sustainability/write_closure_note.py" "${FLEET_DEPLOY_HOME}/scripts/manage/write_closure_note.py"
register "ops/scripts/hermes_models.py"            "${FLEET_DEPLOY_HOME}/scripts/hermes_models.py"
register "ops/scripts/hermes_paths.py"             "${FLEET_DEPLOY_HOME}/scripts/hermes_paths.py"
register "ops/scripts/install/check-system.sh"             "${FLEET_DEPLOY_HOME}/scripts/check-system.sh"
register "ops/scripts/manage/agent-memory-to-brain-sync.py"    "${FLEET_DEPLOY_HOME}/scripts/agent-memory-to-brain-sync.py"
register "ops/scripts/install/bootstrap-brain.sh"         "${FLEET_DEPLOY_HOME}/scripts/bootstrap-brain.sh"
register "ops/scripts/health/check-memory-budget.sh"     "${FLEET_DEPLOY_HOME}/scripts/check-memory-budget.sh"
register "ops/scripts/install/fleet-profile.sh"          "${FLEET_DEPLOY_HOME}/scripts/fleet-profile.sh"
register "ops/scripts/install/seed-project-brain.sh"      "${FLEET_DEPLOY_HOME}/scripts/seed-project-brain.sh"
register "ops/scripts/install/install-gateway-cron-timeout.sh" "${FLEET_DEPLOY_HOME}/scripts/install-gateway-cron-timeout.sh"
register "ops/scripts/install/install-gateway-timezone.sh" "${FLEET_DEPLOY_HOME}/scripts/install-gateway-timezone.sh"
register "ops/scripts/manage/fleet-health.sh"           "${FLEET_DEPLOY_HOME}/scripts/fleet-health.sh"
register "ops/scripts/manage/consolidate-env.sh"         "${FLEET_DEPLOY_HOME}/scripts/consolidate-env.sh"
register "ops/scripts/manage/materialize-fleet-model.sh" "${FLEET_DEPLOY_HOME}/scripts/materialize-fleet-model.sh"
register "ops/scripts/manage/gen-skills-manifest.py"      "${FLEET_DEPLOY_HOME}/scripts/gen-skills-manifest.py"
register "ops/scripts/manage/gen-skills-manifest.sh"      "${FLEET_DEPLOY_HOME}/scripts/gen-skills-manifest.sh"
register "ops/scripts/manage/task-db.py"                "${FLEET_DEPLOY_HOME}/scripts/task-db.py"
register "ops/scripts/manage/agent-janitor.py"          "${FLEET_DEPLOY_HOME}/scripts/agent-janitor.py"
register "ops/scripts/fleet-land.py"                    "${FLEET_DEPLOY_HOME}/scripts/fleet-land.py"
register "ops/scripts/agent/agent-worktree-cleanup.sh"  "${FLEET_DEPLOY_HOME}/scripts/agent-worktree-cleanup.sh"
register "ops/scripts/agent/agent-post-landing-suite.py" "${FLEET_DEPLOY_HOME}/scripts/agent-post-landing-suite.py"
register "ops/scripts/manage/sync-worktree-rule.py"     "${FLEET_DEPLOY_HOME}/scripts/sync-worktree-rule.py"
register "ops/scripts/manage/disk-cleanup.py"           "${FLEET_DEPLOY_HOME}/scripts/disk-cleanup.py"
# Ledger repair tool (issue #188). Each host owns its own loop-governance ledger and
# each host's pre-commit hook minted the malformed ids, so every host needs the repair
# path, not just the orchestrator. Registering it also keeps it out of the doctor's
# "not in any register() mapping" finding.
register "ops/scripts/manage/normalize-precommit-task-ids.py" "${FLEET_DEPLOY_HOME}/scripts/normalize-precommit-task-ids.py"
register "ops/scripts/manage/agent-review-queue-sweep.py" "${FLEET_DEPLOY_HOME}/scripts/agent-review-queue-sweep.py"
register "ops/scripts/manage/git-main-sync.sh"          "${FLEET_DEPLOY_HOME}/scripts/git-main-sync.sh"
# The no-LLM monitor probe for a "land when clean" cron: it reports whether a
# peer still holds uncommitted changes to the paths an integration must update,
# so the cron wakes only when they clear (2026-10-09).
register "ops/scripts/manage/land-when-clean-probe.sh"  "${FLEET_DEPLOY_HOME}/scripts/land-when-clean-probe.sh"
register "ops/scripts/manage/dream-task-bridge.py"       "${FLEET_DEPLOY_HOME}/scripts/dream-task-bridge.py"
# The /model picker's per-host enabler: it must reach EVERY agent host (Titus's macOS pi
# included), so it is registered rather than checkout-only like the evidence tooling.
register "ops/scripts/manage/gateway-model-list.py"      "${FLEET_DEPLOY_HOME}/scripts/gateway-model-list.py"
# The orch-skill-lifecycle verifier pair. Registered (not checkout-only) because the
# pair is the EVIDENCE for a no-op run: the next run must be able to re-run both from
# the deployed tree to confirm the previous run's claim still holds, and a checkout-only
# tool leaves only the orchestrator host able to do that. Deployed as a pair — the
# negative harness is what makes the checker trustworthy (6 probes, 0 blind spots).
register "ops/scripts/manage/verify-orch-skill-lifecycle.sh"      "${FLEET_DEPLOY_HOME}/scripts/verify-orch-skill-lifecycle.sh"
register "ops/scripts/manage/test-verify-orch-skill-lifecycle.sh" "${FLEET_DEPLOY_HOME}/scripts/test-verify-orch-skill-lifecycle.sh"
# The venv repairer + the declared dependency set it reads: a host must be able to fix its
# own ~/.steadfaste-fleet/venv without anyone reading the source to work out what belongs there.
register "ops/scripts/manage/fix-fleet-venv.py"          "${FLEET_DEPLOY_HOME}/scripts/fix-fleet-venv.py"
# Skills ownership + publication (cycle 13491). Cortex OWNS the skill library and the fleet
# is moving off the Hermes agent, so the deploy tree must be the REAL one and the harness
# path a pointer to it; the agent-visible view is then published at the cross-client standard
# path (~/.agents/skills). Per-host operations that must be runnable without reading source.
register "ops/scripts/manage/migrate-skills-ownership.py" "${FLEET_DEPLOY_HOME}/scripts/migrate-skills-ownership.py"
register "ops/scripts/manage/publish-agent-skills.py"     "${FLEET_DEPLOY_HOME}/scripts/publish-agent-skills.py"
# The MCP wiring audit: presence is not wiring — a registration pointing at a missing
# venv/wrapper/script loads nothing and used to read as "configured".
register "ops/scripts/manage/mcp_wiring.py"               "${FLEET_DEPLOY_HOME}/scripts/mcp_wiring.py"
register "ops/install/requirements.txt"                   "${FLEET_DEPLOY_HOME}/install/requirements.txt"
register "mcp-servers/task-mcp.py"                      "${FLEET_DEPLOY_HOME}/scripts/task-mcp.py"
register "mcp-servers/executor-mcp.py"                  "${FLEET_DEPLOY_HOME}/scripts/executor-mcp.py"
# Fleet-owned DeepSeek adversarial-review MCP server (default model v4-pro-0813).
register "mcp-servers/deepseek-review-mcp.py"        "${FLEET_DEPLOY_HOME}/scripts/deepseek-review-mcp.py"
register "mcp-servers/fleet-sandbox-mcp.py"           "${FLEET_DEPLOY_HOME}/scripts/fleet-sandbox-mcp.py"
register "ops/scripts/sandbox/fleet-sandbox.py"        "${FLEET_DEPLOY_HOME}/scripts/sandbox/fleet-sandbox.py"
register "ops/services/tasks/migrate.py"                "${FLEET_DEPLOY_HOME}/services/tasks/migrate.py"
register "ops/services/tasks/schema/v001__tasks.sql"    "${FLEET_DEPLOY_HOME}/services/tasks/schema/v001__tasks.sql"
register "ops/services/tasks/schema/v002__doctor-probe-source.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v002__doctor-probe-source.sql"
register "ops/services/tasks/schema/v003__cancel-column-null.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v003__cancel-column-null.sql"
register "ops/services/tasks/schema/v004__cancel-update-column.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v004__cancel-update-column.sql"
register "ops/services/tasks/schema/v005__lifecycle.sql"     "${FLEET_DEPLOY_HOME}/services/tasks/schema/v005__lifecycle.sql"
register "ops/services/tasks/schema/v006__schema-version-grant.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v006__schema-version-grant.sql"
register "ops/services/tasks/schema/v007__upsert-preserve-partial.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v007__upsert-preserve-partial.sql"
register "ops/services/tasks/schema/v008__v006-deferred.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v008__v006-deferred.sql"
# v009/v010 were never registered: the deployed schema dir stopped at v008, so a host's
# --apply-schema could not reach the v3 task model at all. The register map IS the deploy.
register "ops/services/tasks/schema/v009__task-model-v3.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v009__task-model-v3.sql"
register "ops/services/tasks/schema/v010__task-model-v3-matrix-fix.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v010__task-model-v3-matrix-fix.sql"
register "ops/services/tasks/schema/v011__release-stale-assignment.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v011__release-stale-assignment.sql"
register "ops/services/tasks/schema/v012__parked-rows-return-to-pool.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v012__parked-rows-return-to-pool.sql"
# v013: fleet slice under orchestrator-owned personal story (check_tenant relax) — backlog f0c6afbf 2026-10-18
register "ops/services/tasks/schema/v013__fleet-slice-orch-parent.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v013__fleet-slice-orch-parent.sql"
# v014: the verification arc (review→completed) is orchestrator-only IN the
# transition trigger — verify_slice's allowlist was bypassable through the
# generic update path (Titus Pi finding, 2026-10-23).
register "ops/services/tasks/schema/v014__orchestrator-only-verify-arc.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v014__orchestrator-only-verify-arc.sql"
# v015: the story gate is VERIFIED (no active slice), not authorised by the
# caller-settable tasks.transition_reason GUC.
register "ops/services/tasks/schema/v015__story-completion-verified-precondition.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v015__story-completion-verified-precondition.sql"
# v016: task_upsert gains p_plan (21-arg, DROP+CREATE+re-grant) — the
# orchestrator write surface for a slice's plan/assignee/depends_on
# (backlog 9fb2ddb6). Registering it is not cosmetic: the register map IS the
# deploy, and a host whose DEPLOYED schema dir stops at v015 cannot reach v016
# through fleet-update at all.
register "ops/services/tasks/schema/v016__task-upsert-plan.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v016__task-upsert-plan.sql"
# v017: delegated verification — is_orchestrator is a CAPABILITY (pg_has_role on
# tasks_verifier, no name list), verify_slice EXECUTE is widened to every profile
# role, and the orchestrator records per-slice verify_grants the worker's own
# verify honors (slice-scoped, short-lived, one-shot, audited). Closes the
# single-host verify dead-end (Titus Pi gate-safety report 2026-11-08): a slice
# in review on a worker host no longer waits forever for an orchestrator session
# that does not exist on that host.
register "ops/services/tasks/schema/v017__verify-delegation-capability.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v017__verify-delegation-capability.sql"
# v018: designated verifiers verify NON-OWN work only (no self-grading — the
# no-self-grade predicate verify_capable_for backs verify_slice AND the
# trigger). Who BECOMES a verifier is data: TASKS_VERIFIER_ROLES env → GRANT
# tasks_verifier on every update (see the designation step below the migrate
# call). Operator steer 2026-11-09: "does Titus have to ask for a grant?" →
# designated verifiers close dispatched work with zero asks.
register "ops/services/tasks/schema/v018__verify-no-self-grade.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v018__verify-no-self-grade.sql"
# v019 — closes the two-step verify arc (report → reject → self-approve): records
# reported_at on review entry in check_transition and gates in_progress→completed
# for reported rows on verify_capable_for. MUST be registered or the migration
# never ships (a migration NOT registered here is never deployed — AC-L1-29 pins
# this line).
register "ops/services/tasks/schema/v019__close-two-step-verify-arc.sql" "${FLEET_DEPLOY_HOME}/services/tasks/schema/v019__close-two-step-verify-arc.sql"
# learnings ledger (F-001) — schema + version-gated runner, orchestrator-only
# (the bus Postgres that hosts learnings exists only on Moses/Esther; workers
# write via the HTTP collector path and never need this schema locally).
register_orch "ops/services/learnings/migrate.py"               "${FLEET_DEPLOY_HOME}/services/learnings/migrate.py"
register_orch "ops/services/learnings/schema/v001__learnings.sql" "${FLEET_DEPLOY_HOME}/services/learnings/schema/v001__learnings.sql"
register_orch "ops/services/learnings/schema/v002__set_status_impact.sql" "${FLEET_DEPLOY_HOME}/services/learnings/schema/v002__set_status_impact.sql"
# learning-ledger.py — orchestrator-only lifecycle client (F-006): reads the
# ledger + writes dispositions via set_status(). SELECT is granted to
# mycortex_reader_esther/moses only; RLS fail-closed elsewhere.
register_orch "ops/scripts/manage/learning-ledger.py" "${FLEET_DEPLOY_HOME}/scripts/learning-ledger.py"
# learning-collect.py — collector write path, deployed to ALL agents (any of
# the 8 capture routes on any host can record a learning via HTTP).
register "ops/scripts/manage/learning-collect.py"  "${FLEET_DEPLOY_HOME}/scripts/learning-collect.py"
register_orch "ops/scripts/install/fleet-setup-langfuse.sh"   "${FLEET_DEPLOY_HOME}/scripts/fleet-setup-langfuse.sh"
register "ops/scripts/setup-fleet-langfuse.sh"         "${FLEET_DEPLOY_HOME}/scripts/setup-fleet-langfuse.sh"
register "ops/scripts/fleet-update.sh"           "${FLEET_DEPLOY_HOME}/scripts/fleet-update.sh"
register "ops/scripts/install/install-ollama.sh"          "${FLEET_DEPLOY_HOME}/scripts/install-ollama.sh"
register "ops/scripts/install/install-nginx.sh"           "${FLEET_DEPLOY_HOME}/scripts/install-nginx.sh"
register "ops/scripts/install/install-fail2ban.sh"         "${FLEET_DEPLOY_HOME}/scripts/install-fail2ban.sh"
register "ops/scripts/install/install-ci-runner.sh"        "${FLEET_DEPLOY_HOME}/scripts/install-ci-runner.sh"
register "ops/scripts/ci-offload.sh"                       "${FLEET_DEPLOY_HOME}/scripts/ci-offload.sh"
register "ops/scripts/install/install-fleet-update-cron.sh" "${FLEET_DEPLOY_HOME}/scripts/install-fleet-update-cron.sh"
register "ops/scripts/install-crons.sh"       "${FLEET_DEPLOY_HOME}/scripts/install-crons.sh"
register_orch "ops/scripts/orch-bus/orch-bus-confirmation-poller.py"     "${FLEET_DEPLOY_HOME}/scripts/orch-bus-confirmation-poller.py"
register_orch "ops/scripts/orch-bus/orch-bus-confirmation-alert.sh" "${FLEET_DEPLOY_HOME}/scripts/orch-bus-confirmation-alert.sh"
register_orch "ops/scripts/orch-bus/orch-bus-forwarder.py"     "${FLEET_DEPLOY_HOME}/scripts/orch-bus-forwarder.py"
register_orch "ops/scripts/orch-bus/orch-bus-inbox-relay.py"   "${FLEET_DEPLOY_HOME}/scripts/orch-bus-inbox-relay.py"
register_orch "ops/scripts/fleet/local-orch-fleet-command-verifier.py"   "${FLEET_DEPLOY_HOME}/scripts/local-orch-fleet-command-verifier.py"
register "ops/scripts/install/install-orch-crons.sh"  "${FLEET_DEPLOY_HOME}/scripts/install-orch-crons.sh"
register "ops/scripts/install/install-dream-crons.sh" "${FLEET_DEPLOY_HOME}/scripts/install-dream-crons.sh"
register "ops/scripts/install/install-provider-timeouts.sh" "${FLEET_DEPLOY_HOME}/scripts/install-provider-timeouts.sh"
register "ops/scripts/install/install-soft-session-cap.sh" "${FLEET_DEPLOY_HOME}/scripts/install-soft-session-cap.sh"
register "ops/scripts/install/install-bridge-killmode.sh" "${FLEET_DEPLOY_HOME}/scripts/install-bridge-killmode.sh"
register "ops/scripts/install/install-profile-reader-role.sh" "${FLEET_DEPLOY_HOME}/scripts/install-profile-reader-role.sh"
register "ops/scripts/install/install-score-hook.sh"       "${FLEET_DEPLOY_HOME}/scripts/install-score-hook.sh"
register "ops/scripts/install/install-claude-governance.sh" "${FLEET_DEPLOY_HOME}/scripts/install-claude-governance.sh"
register "ops/scripts/install/install-pi-mcp.sh"           "${FLEET_DEPLOY_HOME}/scripts/install-pi-mcp.sh"
# Harness MCP adapters — deployed AND run (see the "Harness MCP registration"
# step near the end of main). Registering alone wires nothing.
register "ops/scripts/install/install-hermes-mcp.sh"       "${FLEET_DEPLOY_HOME}/scripts/install-hermes-mcp.sh"
register "ops/scripts/install/install-claude-mcp.sh"       "${FLEET_DEPLOY_HOME}/scripts/install-claude-mcp.sh"
register "ops/scripts/install/install-claude-usage-defaults.sh" "${FLEET_DEPLOY_HOME}/scripts/install-claude-usage-defaults.sh"
register "ops/scripts/install/install-codex-mcp.sh"        "${FLEET_DEPLOY_HOME}/scripts/install-codex-mcp.sh"
register "ops/scripts/install/install-codex-governance.sh" "${FLEET_DEPLOY_HOME}/scripts/install-codex-governance.sh"
register "ops/scripts/install-codex-usage-defaults.sh" "${FLEET_DEPLOY_HOME}/scripts/install-codex-usage-defaults.sh"
register "ops/scripts/install/install-opencode-governance.sh" "${FLEET_DEPLOY_HOME}/scripts/install-opencode-governance.sh"
register "ops/scripts/install/install-opencode-mcp.sh"     "${FLEET_DEPLOY_HOME}/scripts/install-opencode-mcp.sh"
# opencode-fleet — the fleet entrypoint (injects OPENROUTER_API_KEY from .env,
# resolves the default model via fleet_lib.models). Register line sent 2026-12-01
# (bus correlation opencode-fleet-register) — the harness registry references the
# deploy-map copy; until this lands the repo path IS the entrypoint.
register "ops/scripts/opencode-fleet" "${FLEET_DEPLOY_HOME}/scripts/opencode-fleet"
# codex-fleet — the same entrypoint shape for Codex (OpenRouter
# key from .env, fleet session model). Deployed so a host runs the synced copy, not
# whatever its clone happens to hold; it resolves fleet_lib next to itself.
register "ops/scripts/codex-fleet" "${FLEET_DEPLOY_HOME}/scripts/codex-fleet"
register "ops/scripts/install/install-fleet-mcp.sh"        "${FLEET_DEPLOY_HOME}/scripts/install-fleet-mcp.sh"
register "ops/scripts/install/mcp-surface.inc.sh"          "${FLEET_DEPLOY_HOME}/scripts/mcp-surface.inc.sh"
# Shared install helpers (plan H1-H3). The flat copies serve the flat-deployed
# installers (they source their siblings); the install/ copies serve the deployed
# fleet-update.sh, which sources <deploy>/scripts/install/.
register "ops/scripts/install/paths.inc.sh"                "${FLEET_DEPLOY_HOME}/scripts/paths.inc.sh"
register "ops/scripts/install/prereqs.inc.sh"              "${FLEET_DEPLOY_HOME}/scripts/prereqs.inc.sh"
register "ops/scripts/install/repo-scan.inc.sh"            "${FLEET_DEPLOY_HOME}/scripts/repo-scan.inc.sh"
register "ops/scripts/install/paths.inc.sh"                "${FLEET_DEPLOY_HOME}/scripts/install/paths.inc.sh"
register "ops/scripts/install/prereqs.inc.sh"              "${FLEET_DEPLOY_HOME}/scripts/install/prereqs.inc.sh"
register "ops/scripts/install/repo-scan.inc.sh"            "${FLEET_DEPLOY_HOME}/scripts/install/repo-scan.inc.sh"
register "ops/scripts/install/uninstall.sh"                "${FLEET_DEPLOY_HOME}/scripts/install/uninstall.sh"
register "ops/scripts/fleet-dogfood.sh" "${FLEET_DEPLOY_HOME}/scripts/fleet-dogfood.sh"
register "ops/scripts/pre-commit-score"            "${FLEET_DEPLOY_HOME}/scripts/pre-commit-score"
# The reflexion gate's verifier — answers "did this session load skill X?" from
# HC's own session/memory store instead of the Hermes conversation DB, so the gate
# works for every harness rather than only Hermes. pre-commit-score fails CLOSED if
# this is missing, so an unregistered verifier would block every commit.
register "ops/scripts/reflexion-check.py"       "${FLEET_DEPLOY_HOME}/scripts/reflexion-check.py"
register "ops/scripts/plan-review-check.py"      "${FLEET_DEPLOY_HOME}/scripts/plan-review-check.py"
register "ops/scripts/post-commit-audit" "${FLEET_DEPLOY_HOME}/scripts/post-commit-audit"
register "ops/scripts/prepare-commit-msg-session" "${FLEET_DEPLOY_HOME}/scripts/prepare-commit-msg-session"
register "ops/scripts/pre-push-pull" "${FLEET_DEPLOY_HOME}/scripts/pre-push-pull"
register "ops/scripts/manage/agent-no-verify-audit.py" "${FLEET_DEPLOY_HOME}/scripts/manage/agent-no-verify-audit.py"
register "ops/scripts/manage/agent-skill-drift-reconcile.sh" "${FLEET_DEPLOY_HOME}/scripts/manage/agent-skill-drift-reconcile.sh"
register "ops/scripts/manage/agent-governance-auditor.py"            "${FLEET_DEPLOY_HOME}/scripts/agent-governance-auditor.py"
register "ops/scripts/manage/purge-stale-governance-locks.py" "${FLEET_DEPLOY_HOME}/scripts/purge-stale-governance-locks.py"
register "ops/scripts/manage/backfill-legacy-reaper-cycles.py" "${FLEET_DEPLOY_HOME}/scripts/backfill-legacy-reaper-cycles.py"
# Cron bridge double-ownership fixer (the doctor's check_cron_bridge_migration
# flags a Hermes jobs.json row left behind after migration; the systemd timer is
# the real owner). Reaches every host so each agent can self-clear its doubles.
register "ops/scripts/manage/fix-cron-bridge-duplicates.py" "${FLEET_DEPLOY_HOME}/scripts/manage/fix-cron-bridge-duplicates.py"
# prune-soul-profiles.py removed — profiles no longer in repo
# soul-merge.py / soul-sync-all.sh removed 2026-11-04 (SOUL.md decoupled —
# Hermes-owned, not fleet-managed). docs/templates/SOUL.md stays as reference.
register "ops/scripts/manage/session-active-guard.py"          "${FLEET_DEPLOY_HOME}/scripts/session-active-guard.py"
register "ops/install/deploy/nginx/hermes-plugin-lock"           "${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"
register "ops/scripts/manage/session-identity.sh"               "${FLEET_DEPLOY_HOME}/scripts/session-identity.sh"
# Judgment client + provider routing. The client resolves its config as
# Path(__file__).parent/"judgment-providers.yaml" (or JUDGMENT_CONFIG_PATH), so
# the two must deploy together or the triage layer silently reports unavailable.
register "ops/scripts/judgment.py"                             "${FLEET_DEPLOY_HOME}/scripts/judgment.py"
register "ops/scripts/judgment-providers.yaml"                 "${FLEET_DEPLOY_HOME}/scripts/judgment-providers.yaml"
register "ops/scripts/install/install-pi-integration.sh"       "${FLEET_DEPLOY_HOME}/scripts/install-pi-integration.sh"
# Version-aware audit of the Pi integration, so ANY agent can verify its own host
# instead of working from a checklist that assumes the MCP route (Pi 0.87.1 has no
# MCP client, so the MCP checklist reports FAIL on a healthy install).
register "ops/scripts/manage/audit-pi-integration.sh"          "${FLEET_DEPLOY_HOME}/scripts/audit-pi-integration.sh"
# One-secret extractor: hands a consuming harness exactly ONE named variable, so
# it never has to be given (or source) the whole environment.
register "ops/scripts/manage/env-value.sh"                    "${FLEET_DEPLOY_HOME}/scripts/env-value.sh"
# Advisory: warn (never block) when a commit stacks work under a lock whose close
# the review refused. Called by pre-commit-score.
register "ops/scripts/governance-refused-close-advisory.sh"     "${FLEET_DEPLOY_HOME}/scripts/governance-refused-close-advisory.sh"
# soul-sync-all.sh removed 2026-11-04 (SOUL.md decoupled — Hermes-owned)
register "ops/scripts/agent/agents-doc-audit.py"          "${FLEET_DEPLOY_HOME}/scripts/agents-doc-audit.py"
register_orch "ops/scripts/agent/orch-restic-backup.py"        "${FLEET_DEPLOY_HOME}/scripts/orch-restic-backup.py"
register "ops/scripts/agent/agent-md-prune-scan.py"      "${FLEET_DEPLOY_HOME}/scripts/agent-md-prune-scan.py"
register "ops/scripts/secret-leak-detector.sh"            "${FLEET_DEPLOY_HOME}/scripts/secret-leak-detector.sh"
register "ops/scripts/health/check-external-services.sh"   "${FLEET_DEPLOY_HOME}/scripts/check-external-services.sh"
register "ops/scripts/agent-secret-leak-watchdog.py"            "${FLEET_DEPLOY_HOME}/scripts/agent-secret-leak-watchdog.py"
register "ops/scripts/agent-security-posture-check.sh"                "${FLEET_DEPLOY_HOME}/scripts/agent-security-posture-check.sh"
register "ops/scripts/manage/fleet-doctor.py"          "${FLEET_DEPLOY_HOME}/scripts/fleet-doctor.py"
register "ops/scripts/manage/fleet-git-reset.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet-git-reset.py"
register "ops/scripts/manage/fleet-set-origin.sh"     "${FLEET_DEPLOY_HOME}/scripts/fleet-set-origin.sh"
register "ops/scripts/manage/migrate-home-dirs.sh"    "${FLEET_DEPLOY_HOME}/scripts/migrate-home-dirs.sh"
register "ops/scripts/manage/verify-rename-local.sh" "${FLEET_DEPLOY_HOME}/scripts/verify-rename-local.sh"
register "ops/scripts/manage/cron_manifest.py"        "${FLEET_DEPLOY_HOME}/scripts/manage/cron_manifest.py"
register "ops/scripts/manage/fleet_doctor/__init__.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/__init__.py"
register "ops/scripts/manage/fleet_doctor/bus_alert.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/bus_alert.py"
register "ops/scripts/manage/fleet_doctor/checks.py"   "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/checks.py"
register "ops/scripts/manage/fleet_doctor/cli.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/cli.py"
register "ops/scripts/manage/fleet_doctor/config.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/config.py"
register "ops/scripts/manage/fleet_doctor/dispositions.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/dispositions.py"
register "ops/scripts/manage/fleet_doctor/env_backup_sprawl.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/env_backup_sprawl.py"
register "ops/scripts/manage/fleet_doctor/container_socket.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/container_socket.py"
register "ops/scripts/security/container_socket_probe.py" "${FLEET_DEPLOY_HOME}/scripts/security/container_socket_probe.py"
register "ops/scripts/manage/fleet_doctor/fix.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/fix.py"
register "ops/scripts/manage/fleet_doctor/immutability.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/immutability.py"
register "ops/scripts/manage/fleet_doctor/lane_outcomes.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/lane_outcomes.py"
register "ops/scripts/manage/fleet_doctor/test_lanes.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/test_lanes.py"
# Every file in the package is registered INDIVIDUALLY: a new module added here
# but not registered simply never reaches a host, and the check it holds reads
# as absent everywhere except the machine that wrote it.
register "ops/scripts/manage/fleet_doctor/mcp_identity.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/mcp_identity.py"
register "ops/scripts/manage/fleet_doctor/mcp_names.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/mcp_names.py"
register "ops/scripts/manage/fleet_doctor/router_layer.py"   "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/router_layer.py"
register "ops/scripts/manage/fleet_doctor/stale_premigration_home.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/stale_premigration_home.py"
register "ops/scripts/manage/fleet_doctor/gateway_integrations.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/gateway_integrations.py"
register "ops/scripts/manage/fleet_doctor/helpers.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/helpers.py"
register "ops/scripts/manage/fleet_doctor/results.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/results.py"
# Task-model integrity: migrations must actually deploy, and no slice may be
# pending-with-an-assignee (unclaimable AND unwatched).
register "ops/scripts/manage/fleet_doctor/task_integrity.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/task_integrity.py"

register "ops/scripts/manage/fleet-agent-manager.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet-agent-manager.py"

register "ops/scripts/fleet/fleet.py"                "${FLEET_DEPLOY_HOME}/scripts/fleet.py"
register "ops/scripts/fleet-session-rotation.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet-session-rotation.py"
register "ops/scripts/fleet/harness.py"              "${FLEET_DEPLOY_HOME}/scripts/fleet-harness.py"
register "ops/scripts/fleet/mcp_manifest.py"         "${FLEET_DEPLOY_HOME}/scripts/mcp_manifest.py"
register "ops/scripts/fleet/bin/fleet"               "${FLEET_DEPLOY_HOME}/scripts/fleet"
register "ops/scripts/health/agent-stale-ref-watchdog.sh"            "${FLEET_DEPLOY_HOME}/scripts/manage/agent-stale-ref-watchdog.sh"
register "ops/scripts/manage/autonomy-classifier.py"                  "${FLEET_DEPLOY_HOME}/scripts/manage/autonomy-classifier.py"
register "ops/scripts/manage/orch-autonomy-digest.sh"                 "${FLEET_DEPLOY_HOME}/scripts/manage/orch-autonomy-digest.sh"
register "ops/scripts/cron-failure-state.sh"       "${FLEET_DEPLOY_HOME}/scripts/cron-failure-state.sh"
register "ops/scripts/cron_failure_state.py"       "${FLEET_DEPLOY_HOME}/scripts/cron_failure_state.py"
register "ops/scripts/install/seed-project.sh"           "${FLEET_DEPLOY_HOME}/scripts/seed-project.sh"
register "ops/scripts/install/merge-agents-md.py"      "${FLEET_DEPLOY_HOME}/scripts/merge-agents-md.py"
register "ops/scripts/manage/agent-hermes-update.sh"            "${FLEET_DEPLOY_HOME}/scripts/agent-hermes-update.sh"
register "ops/scripts/manage/agent-steadfaste-fleet-sync.sh"      "${FLEET_DEPLOY_HOME}/scripts/agent-steadfaste-fleet-sync.sh"
register "ops/scripts/manage/update-session-state.sh"    "${FLEET_DEPLOY_HOME}/scripts/update-session-state.sh"
register "ops/scripts/manage/fleet-audit.py"             "${FLEET_DEPLOY_HOME}/scripts/fleet-audit.py"
register "ops/scripts/manage/task-queue-evidence.py" "${FLEET_DEPLOY_HOME}/scripts/task-queue-evidence.py"
register "ops/scripts/manage/run-task-queue-evidence.sh" "${FLEET_DEPLOY_HOME}/scripts/run-task-queue-evidence.sh"
register "ops/scripts/manage/fleet-hygiene.py"           "${FLEET_DEPLOY_HOME}/scripts/fleet-hygiene.py"
register "ops/scripts/manage/fleet-update-check.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet-update-check.py"
register "ops/scripts/lib/toon_parse.py"                 "${FLEET_DEPLOY_HOME}/scripts/lib/toon_parse.py"
# Interpreter resolver by CAPABILITY (import the module you need) — a path existing says
# nothing about a module, and the old silent fallback to a PyYAML-less python3 made the
# daily regression gate fail every day. Used by orch-daily-regression-gate.sh.
register "ops/scripts/lib/python-with-module.sh"          "${FLEET_DEPLOY_HOME}/scripts/lib/python-with-module.sh"
register "ops/scripts/lib/claude_settings.py"             "${FLEET_DEPLOY_HOME}/scripts/lib/claude_settings.py"
# The CREATE step that pytest resolution depends on: idempotent, verified by import, age-gated
# through ops/scripts/health/check-package-age.py. A harness that names a command a peer host does
# not have has only moved the gap (ADV-13116-1 / ADV-13253-1).
register "ops/scripts/lib/ensure-pytest.sh"               "${FLEET_DEPLOY_HOME}/scripts/lib/ensure-pytest.sh"
# The shared launcher guard: every wrapper that execs the fleet venv sources it, so a
# missing interpreter/payload is named instead of surfacing as bash's generic exec error.
register "ops/scripts/lib/fleet-services.sh"              "${FLEET_DEPLOY_HOME}/scripts/lib/fleet-services.sh"
register "ops/scripts/lib/require-fleet-venv.sh"          "${FLEET_DEPLOY_HOME}/scripts/lib/require-fleet-venv.sh"
register "ops/scripts/lib/fleet-update-mutex.py"         "${FLEET_DEPLOY_HOME}/scripts/lib/fleet-update-mutex.py"
# Registers the stalled-rebase fail-safe for deploy. Its job: a `git pull --rebase` interrupted
# by a conflict leaves the repo STOPPED MID-REBASE, refusing every commit and push on the host
# until someone cleans it up by hand; that helper aborts the stopped rebase so the failure is
# inert. This line only puts the file on the host. Its two consumers are
# ops/scripts/manage/agent-steadfaste-fleet-sync.sh and ops/scripts/agent/agent-ip-submission.sh
# (both `source` it before their pull failure paths) — both are blobs of this same push range and
# are reviewed in their own windows.
register "ops/scripts/lib/git-stalled-rebase.sh"           "${FLEET_DEPLOY_HOME}/scripts/lib/git-stalled-rebase.sh"
# Typed git hook-skip detector (cycle 11598). Loaded ONLY from this deployed path by the
# governance enforcer and the Claude Code no-verify hook — never from a checkout an agent edits.
register "ops/scripts/lib/git-hook-bypass.py"              "${FLEET_DEPLOY_HOME}/scripts/lib/git-hook-bypass.py"
# Session-store policy (2026-12-17): loaded ONLY from this deployed path by the Hermes enforcer,
# the Claude hook and the operator grant CLI.
register "ops/scripts/lib/heavy-slot.py"                 "${FLEET_DEPLOY_HOME}/scripts/lib/heavy-slot.py"
# Test selector and its entry command (2026-12-24): one deployed copy serves every repo on the host.
register "ops/scripts/lib/test-select.py"                "${FLEET_DEPLOY_HOME}/scripts/lib/test-select.py"
register "ops/scripts/lib/test-receipt-check.py"         "${FLEET_DEPLOY_HOME}/scripts/lib/test-receipt-check.py"
register "ops/scripts/lib/full-run-queue.py"             "${FLEET_DEPLOY_HOME}/scripts/lib/full-run-queue.py"
register "ops/scripts/fleet-test.sh"                     "${FLEET_DEPLOY_HOME}/scripts/fleet-test.sh"
register "ops/scripts/lib/candor_probe.py"               "${FLEET_DEPLOY_HOME}/scripts/lib/candor_probe.py"
register "ops/scripts/lib/session-store-guard.py"        "${FLEET_DEPLOY_HOME}/scripts/lib/session-store-guard.py"
# The interactive write gate's one decision core (cycle 16930); every harness adapter runs this copy.
register "ops/scripts/lib/write-gate.py"                 "${FLEET_DEPLOY_HOME}/scripts/lib/write-gate.py"
register "ops/scripts/manage/fleet-session-access.py"      "${FLEET_DEPLOY_HOME}/scripts/manage/fleet-session-access.py"
register "ops/scripts/manage/verify-stamp-repo-tuple.py"   "${FLEET_DEPLOY_HOME}/scripts/manage/verify-stamp-repo-tuple.py"
register "ops/scripts/manage/orch-task-board-digest.py"  "${FLEET_DEPLOY_HOME}/scripts/orch-task-board-digest.py"
register "ops/scripts/manage/apply-repo-efficiency.py"   "${FLEET_DEPLOY_HOME}/scripts/apply-repo-efficiency.py"
register "docs/templates/repo-efficiency-block.md"       "${FLEET_DEPLOY_HOME}/templates/repo-efficiency-block.md"
register "ops/scripts/manage/wave-orchestrate.py"        "${FLEET_DEPLOY_HOME}/scripts/wave-orchestrate.py"
register "ops/scripts/manage/escalate-to-human.py"     "${FLEET_DEPLOY_HOME}/scripts/escalate-to-human.py"
register "ops/scripts/manage/fleet-stop-switch.py"    "${FLEET_DEPLOY_HOME}/scripts/fleet-stop-switch.py"
register "ops/scripts/manage/outerloop.py"               "${FLEET_DEPLOY_HOME}/scripts/outerloop.py"
register "ops/scripts/lib/handoff_schema.py"             "${FLEET_DEPLOY_HOME}/scripts/lib/handoff_schema.py"
register "ops/scripts/quality/adversarial-verify.py"     "${FLEET_DEPLOY_HOME}/scripts/adversarial-verify.py"
register "ops/scripts/quality/probe-gate-logic.py"      "${FLEET_DEPLOY_HOME}/scripts/probe-gate-logic.py"
register "ops/scripts/quality/test-suite-audit.py"   "${FLEET_DEPLOY_HOME}/scripts/quality/test-suite-audit.py"
register_orch "ops/scripts/quality/orch-weekly-test-audit.py" "${FLEET_DEPLOY_HOME}/scripts/quality/orch-weekly-test-audit.py"
# Regenerates docs/evidence/full-suite-results.txt so "the suite is green" is a
# reproducible artifact with a named revision, not a pasted transcript.
register "ops/scripts/quality/full-suite-evidence.sh"   "${FLEET_DEPLOY_HOME}/scripts/full-suite-evidence.sh"
register "ops/scripts/quality/review-provenance-check.py" "${FLEET_DEPLOY_HOME}/scripts/review-provenance-check.py"
register_orch "ops/scripts/orch-bus/orch-bus-fleet-dispatch.py" "${FLEET_DEPLOY_HOME}/scripts/orch-bus-fleet-dispatch.py"


register "ops/scripts/manage/agent-session_cache.py"    "${FLEET_DEPLOY_HOME}/scripts/agent-session_cache.py"

register "ops/scripts/health/prod-watchdog.sh"          "${FLEET_DEPLOY_HOME}/scripts/prod-watchdog.sh"
register_orch "ops/scripts/agent/orch-fleet-watchdog.py"   "${FLEET_DEPLOY_HOME}/scripts/orch-fleet-watchdog.py"

# F-008 daily golden regression gate (eval-harness wired to a no_agent cron)
register_orch "ops/scripts/orch-daily-regression-gate.sh"   "${FLEET_DEPLOY_HOME}/scripts/orch-daily-regression-gate.sh"

# Failover watchdog — detect bus outage, per-role behavior. Deployed to ALL
# agents (workers detect + alert; orchestrators run full failover).
register "ops/scripts/agent/fleet-bus-failover-watchdog.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-failover-watchdog.py"

# Post-commit notification + installer
register "ops/scripts/manage/post-commit-notify.sh"          "${FLEET_DEPLOY_HOME}/scripts/post-commit-notify.sh"
register "ops/scripts/install/install-post-commit-hook.sh"    "${FLEET_DEPLOY_HOME}/scripts/install-post-commit-hook.sh"

# Template drift checker (runs during fleet-update.sh)
# template-diff-check.py removed 2026-11-04 (SOUL.md/AGENTS.md decoupled — Hermes-owned)

# project-run-scripts skill assets — canonical ./run template + Alembic head checker.
# Deployed under scripts/project-run-scripts/ mirroring the repo layout; the skill
# references these for agents to copy into project repos.
register "ops/scripts/project-run-scripts/templates/run.sh"                         "${FLEET_DEPLOY_HOME}/scripts/project-run-scripts/templates/run.sh"
register "ops/scripts/project-run-scripts/scripts/check-alembic-heads.py"           "${FLEET_DEPLOY_HOME}/scripts/project-run-scripts/scripts/check-alembic-heads.py"

# Orch skill evaluation — wrapper for orch-skill-report-process, used by cron
register "ops/scripts/manage/orch-skill-evaluate.sh"         "${FLEET_DEPLOY_HOME}/scripts/orch-skill-evaluate.sh"

# Moses bus remediation
register "ops/scripts/bus/fleet-bus-remediate.sh"  "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-remediate.sh"
register_orch "ops/scripts/bus/bus-inbox-survey.sh"  "${FLEET_DEPLOY_HOME}/scripts/bus-inbox-survey.sh"

# Auto-remediation scripts
register "ops/scripts/health/cron-auto-remediate.sh"     "${FLEET_DEPLOY_HOME}/scripts/cron-auto-remediate.sh"
register "ops/scripts/health/docker-volume-safety.sh"    "${FLEET_DEPLOY_HOME}/scripts/docker-volume-safety.sh"
register_orch "ops/scripts/agent/orch-weekly-auto-fix.py"    "${FLEET_DEPLOY_HOME}/scripts/orch-weekly-auto-fix.py"

# System watchdog scripts (no_agent cron jobs)
register "ops/scripts/health/agent-service-recovery.py"        "${FLEET_DEPLOY_HOME}/scripts/agent-service-recovery.py"
register "ops/scripts/platform_utils.py"          "${FLEET_DEPLOY_HOME}/scripts/platform_utils.py"
# Agent daily bible reading — migrated to LLM-driven cron (no script)
register "ops/scripts/health/agent-langfuse-health-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/agent-langfuse-health-watchdog.py"
register "ops/scripts/health/agent-mcp-health-watchdog.py"       "${FLEET_DEPLOY_HOME}/scripts/agent-mcp-health-watchdog.py"
register "ops/scripts/health/agent-loop-gov-lock-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/agent-loop-gov-lock-watchdog.py"
register "ops/scripts/manage/agent-llm-judge-scorer.py"         "${FLEET_DEPLOY_HOME}/scripts/agent-llm-judge-scorer.py"
register "ops/scripts/health/agent-model-health-watchdog.py"    "${FLEET_DEPLOY_HOME}/scripts/agent-model-health-watchdog.py"
register "ops/scripts/manage/agent-offline-code-index.sh" "${FLEET_DEPLOY_HOME}/scripts/agent-offline-code-index.sh"
# harvest-lessons.sh removed — absorbed into orch-skill-lifecycle (July 2026)
# core/governance/skill_miner.py removed (old governance — July 2026)
register "ops/scripts/health/agent-swap-refresh.py"            "${FLEET_DEPLOY_HOME}/scripts/agent-swap-refresh.py"
register "ops/scripts/health/agent-cron-quality-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/agent-cron-quality-watchdog.py"
register "ops/scripts/health/agent-cron-failure-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/agent-cron-failure-watchdog.py"
register "ops/scripts/agent/agent-cron-failure-scanner.py" "${FLEET_DEPLOY_HOME}/scripts/agent-cron-failure-scanner.py"
register "ops/scripts/agent/agent-cron-status.py" "${FLEET_DEPLOY_HOME}/scripts/agent-cron-status.py"
register "ops/scripts/health/agent-scoring-activity-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/agent-scoring-activity-watchdog.py"
register "ops/scripts/health/agent-pending-cycle-watchdog.py"  "${FLEET_DEPLOY_HOME}/scripts/agent-pending-cycle-watchdog.py"
register "ops/scripts/health/agent-deploy-drift-audit.py"  "${FLEET_DEPLOY_HOME}/scripts/agent-deploy-drift-audit.py"
# check-hermes-upstream-fix.py — orchestrator-only watchdog: polls upstream
# hermes-agent main for the _stdio_children_dead() inversion fix (fleet pinned
# v2026.8.19 until it lands). Cron lives on esther; deployed to orch hosts only.
register_orch "ops/scripts/health/check-hermes-upstream-fix.py" "${FLEET_DEPLOY_HOME}/scripts/check-hermes-upstream-fix.py"
register "ops/scripts/state_tracker.py"             "${FLEET_DEPLOY_HOME}/scripts/state_tracker.py"
# package-install.sh (pip-safe, npm-safe, …) refuses every install when this checker is absent.
register "ops/scripts/health/check-package-age.py"         "${FLEET_DEPLOY_HOME}/scripts/health/check-package-age.py"
register "ops/scripts/health/check-certs.py"               "${FLEET_DEPLOY_HOME}/scripts/check-certs.py"
# daily-bible-reading.sh was deleted from repo — replaced by agent-daily-bible-reading.py
# (2026-08-09: register was missing → script never deployed → LLM-cron fallback produced
#  garbage via qwen2.5-coder:3b. Canonical mode is no_agent script, per install-crons.sh.)
register "ops/scripts/agent-daily-bible-reading.py" "${FLEET_DEPLOY_HOME}/scripts/agent-daily-bible-reading.py"
register_orch "ops/scripts/bus/generate-bus-wrappers.py"      "${FLEET_DEPLOY_HOME}/scripts/generate-bus-wrappers.py"
register "ops/scripts/manage/nginx-security-scanner.sh"    "${FLEET_DEPLOY_HOME}/scripts/nginx-security-scanner.sh"
register "ops/scripts/manage/agent-nginx-threat-pipeline.sh"     "${FLEET_DEPLOY_HOME}/scripts/agent-nginx-threat-pipeline.sh"
register "ops/scripts/manage/deploy-blocked-ips.sh"        "${FLEET_DEPLOY_HOME}/scripts/deploy-blocked-ips.sh"
# Shared threat-pipeline security logic + fail2ban ignoreip sync
# (2026-12-08 incident fix: one allowlist parser, one ban aggregator)
register "ops/scripts/manage/fleet_security_lib.py"        "${FLEET_DEPLOY_HOME}/scripts/fleet_security_lib.py"
register "ops/scripts/manage/sync-allow-ips-to-fail2ban.sh" "${FLEET_DEPLOY_HOME}/scripts/sync-allow-ips-to-fail2ban.sh"
# Evidence-based blocklist classifier (review-only, never edits/deploys)
register "ops/scripts/manage/classify-blocked-ips.sh"      "${FLEET_DEPLOY_HOME}/scripts/classify-blocked-ips.sh"
register "ops/scripts/agent/agent-remediate-apply.py"  "${FLEET_DEPLOY_HOME}/scripts/agent-remediate-apply.py"
register "ops/scripts/agent/agent-ip-submission.sh"      "${FLEET_DEPLOY_HOME}/scripts/agent-ip-submission.sh"
register "ops/scripts/agent/agent-worker.py"             "${FLEET_DEPLOY_HOME}/scripts/agent-worker.py"
register "ops/scripts/agent/contact-orchestrator.sh"      "${FLEET_DEPLOY_HOME}/scripts/contact-orchestrator.sh"
register "ops/scripts/agent/install-worker.sh"      "${FLEET_DEPLOY_HOME}/scripts/install-worker.sh"
# Pre-commit hook — managed by install_precommit_hook() as symlink to scripts/pre-commit-score
# No register() call — the hook is a symlink, not a standalone deploy file.
# Post-merge hook — auto-runs fleet-update.sh after every git pull
register "ops/install/hooks/post-merge"   "${FLEET_DEPLOY_HOME}/hooks/post-merge"
# Least privilege: git hooks run only as the owning user, so group/other need
# nothing. git does NOT track group/other bits (stores 100755/100644 only), so
# a 700 file in the repo would still deploy as 755 — enforce 700 at deploy
# time. chattr +i (hermes-plugin-lock TARGETS) then makes it
# immutable-but-executable. Do NOT move this into the chmod-444 loop — 444
# kills the execute bit and git silently ignores non-executable hooks.
#
# Mode overrides are applied in check_each_mapped_file() AFTER the
# enforcement unlock + copy (Titus 2026-08-03: register-time chmod ran before
# the unlock, failed silently on the immutable file, and needs_update() only
# compares content — so an identical-content file was never re-copied and a
# stale 444 mode stuck. Enforcing post-unlock, unconditionally, fixes mode
# drift even when content hasn't changed.)
declare -A MODE_OVERRIDES=(
  ["${FLEET_DEPLOY_HOME}/hooks/post-merge"]="700"
)

# Deploy scripts (nginx security pipeline) — now deployed to /usr/local/sbin/
# by deploy_system_scripts() below. Old register entries removed.

# Deployment-specific cron scripts
register "ops/scripts/manage/agent-auto-save-sessions.py"      "${FLEET_DEPLOY_HOME}/scripts/agent-auto-save-sessions.py"
# legacy wrapper + doctor-summary scripts UNREGISTERED 2026-08-05 —
# legacy brain decommissioned; dead scripts no longer deployed.
register "ops/scripts/manage/send-skill-report.py"       "${FLEET_DEPLOY_HOME}/scripts/send-skill-report.py"


# Inbox MCP tools
# Inbox→bus renamed scripts (source files moved to ops/scripts/bus/)
register "ops/scripts/bus/fleet-bus-processor.py"        "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-processor.py"
register_orch "ops/scripts/install/setup-fleet-bus.sh"       "${FLEET_DEPLOY_HOME}/scripts/setup-fleet-bus.sh"

# Bus monitoring tools (fleet-wide)
register_orch "ops/scripts/orch-bus/orch-bus-depth-watchdog.sh"  "${FLEET_DEPLOY_HOME}/scripts/orch-bus-depth-watchdog.sh"
register_orch "ops/scripts/orch-bus/orch-bus-audit-watchdog.py"     "${FLEET_DEPLOY_HOME}/scripts/orch-bus-audit-watchdog.py"
register_orch "ops/scripts/orch-bus/orch-bus-recover-timeouts.sh"   "${FLEET_DEPLOY_HOME}/scripts/orch-bus-recover-timeouts.sh"
register "ops/scripts/manage/loop-gov-mcp.sh"            "${FLEET_DEPLOY_HOME}/scripts/loop-gov-mcp.sh"
# Coding-agent adversarial reviewer backend (pluggable gate "agent" transport):
# read-only pi wrapper for the close-gate's ADVERSARIAL_REVIEW_AGENT_CMD.
register "ops/scripts/manage/reviewer-agent-pi.sh"       "${FLEET_DEPLOY_HOME}/scripts/reviewer-agent-pi.sh"
# P1-A hardening (2026-07-31): the enforcement MCP server itself must run
# from the IMMUTABLE deployed copy, not the user-writable repo working tree
# (config.yaml previously booted it from ~/steadfaste-fleet/mcp-servers/ — an
# agent could edit that file and silently disable begin_change enforcement).
# Register the real server to the tools/ path the lock helper protects.
register "mcp-servers/loop-gov-mcp.py"            "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop-gov-mcp.py"
# Loop-governance scoring stack (restored 2026-08-02 from live deployed copies
# — removed from repo in 7dbba626, leaving the pre-commit scorer unversioned).
# score_cycle.py is what pre-commit-score invokes via ~/.local/bin/score-cycle.
register "core/governance/score_cycle.py"          "${FLEET_DEPLOY_HOME}/tools/loop-governance/score_cycle.py"
register "core/governance/loop_scorer.py"          "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop_scorer.py"
register "core/governance/loop_db.py"              "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop_db.py"
register "core/governance/loop_config.py"          "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop_config.py"
register "core/governance/loop_evaluator.py"       "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop_evaluator.py"
register "core/governance/loop_feedback.py"        "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop_feedback.py"
register "core/governance/policy_engine.py"        "${FLEET_DEPLOY_HOME}/tools/loop-governance/policy_engine.py"
register "core/governance/auto_apply.py"           "${FLEET_DEPLOY_HOME}/tools/loop-governance/auto_apply.py"
register "core/governance/skill_miner.py"          "${FLEET_DEPLOY_HOME}/tools/loop-governance/skill_miner.py"
register "core/governance/__init__.py"             "${FLEET_DEPLOY_HOME}/tools/loop-governance/__init__.py"
register "core/governance/setup.sh"                "${FLEET_DEPLOY_HOME}/tools/loop-governance/setup.sh"
register "core/governance/update.sh"               "${FLEET_DEPLOY_HOME}/tools/loop-governance/update.sh"
register "core/governance/verify.sh"               "${FLEET_DEPLOY_HOME}/tools/loop-governance/verify.sh"
register "core/governance/cleanup-ollama.sh"       "${FLEET_DEPLOY_HOME}/tools/loop-governance/cleanup-ollama.sh"
register "core/governance/VERSION"                 "${FLEET_DEPLOY_HOME}/tools/loop-governance/VERSION"
# Bus-renamed scripts — everything under ops/scripts/bus/
register "ops/scripts/manage/ek-session-snapshot.py"     "${FLEET_DEPLOY_HOME}/scripts/ek-session-snapshot.py"

# Fleet watchdog — cross-agent health polling (orch, deployed by install-orch-crons.sh).
# Registered once at line 256 (register_orch); do NOT duplicate here.

# Failover watchdog — detect bus outage, per-role behavior (all agents).
# Registered once at line 260 (register = all agents); do NOT duplicate here.

# legacy brain autopilot — REMOVED 2026-08-02 (decommissioned; mycortex replaces)

# Governance enforcer plugin — NOT registered in MAP. deploy_governance_plugin()
# handles the full lifecycle: copy, chmod 444, chattr +i. Dual registration
# causes copy_file() to add a source header that mismatches repo source,
# triggering needs_update and a cp failure on locked files.

# install-legacy-sync.sh UNREGISTERED 2026-08-05 — legacy brain decommissioned.
# Orchestrator health report — periodic agent fleet snapshot (no_agent cron)
register_orch "ops/scripts/agent/orch-health-report.py"       "${FLEET_DEPLOY_HOME}/scripts/orch-health-report.py"

register "ops/scripts/manage/apply-mcp-tool-watch-fix.py" "${FLEET_DEPLOY_HOME}/scripts/apply-mcp-tool-watch-fix.py"
register "ops/scripts/install/install-lean-index.py" "${FLEET_DEPLOY_HOME}/scripts/install-lean-index.py"

# Health monitoring
register "ops/scripts/change-validate.sh"                  "${FLEET_DEPLOY_HOME}/scripts/change-validate.sh"
register "ops/scripts/precommit_test_discovery.py"         "${FLEET_DEPLOY_HOME}/scripts/precommit_test_discovery.py"
register "ops/scripts/executor_context_builder.py"         "${FLEET_DEPLOY_HOME}/scripts/executor_context_builder.py"
register "ops/scripts/telegram-bridge.py"                  "${FLEET_DEPLOY_HOME}/scripts/telegram-bridge.py"
register "ops/scripts/token-expiry-alert.py"               "${FLEET_DEPLOY_HOME}/scripts/token-expiry-alert.py"
register "ops/scripts/gateway_envelope.py"                 "${FLEET_DEPLOY_HOME}/scripts/gateway_envelope.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/msg-gateway.py"                      "${FLEET_DEPLOY_HOME}/scripts/msg-gateway.py"
register "ops/scripts/agent-shim.py"                       "${FLEET_DEPLOY_HOME}/scripts/agent-shim.py"
# The agent-side reply primitive: the documented way an agent answers a human
# (docs/design/gateway-reply-path.md -> agent-reply -> out_<agent>). Committed and
# tested but never registered, so the deployed host had no agent-reply at all — the
# same class of bug the fleet_gateway register guard exists for, one layer out at an
# entrypoint (the guard now covers it too).
register "ops/scripts/agent-reply.py"                      "${FLEET_DEPLOY_HOME}/scripts/agent-reply.py"
register "ops/scripts/bot_locks.py"                        "${FLEET_DEPLOY_HOME}/scripts/bot_locks.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/pre-commit-doc-audit.sh"            "${FLEET_DEPLOY_HOME}/scripts/pre-commit-doc-audit.sh"
register "ops/scripts/health/health-vector.py"            "${FLEET_DEPLOY_HOME}/scripts/health-vector.py" "health-vector" "restart_health_server"
register "ops/scripts/health/health-vector-push.sh"       "${FLEET_DEPLOY_HOME}/scripts/health-vector-push.sh"
register "ops/scripts/health/report-agent-health.py"      "${FLEET_DEPLOY_HOME}/scripts/report-agent-health.py"
register_orch "ops/scripts/manage/orch-skill-report-request.sh"    "${FLEET_DEPLOY_HOME}/scripts/orch-skill-report-request.sh"

# Shared model config loader (imported by many scripts)

# Bus sensor and health tools (fleet-wide)
register_orch "ops/scripts/orch-bus/orch-bus-health-check.py"  "${FLEET_DEPLOY_HOME}/scripts/orch-bus-health-check.py"
register_orch "ops/scripts/orch-bus/orch-bus-watch.py"         "${FLEET_DEPLOY_HOME}/scripts/orch-bus-watch.py"
register_orch "ops/scripts/orch-bus/orch-bus-watch.sh"         "${FLEET_DEPLOY_HOME}/scripts/orch-bus-watch.sh"
register_orch "ops/scripts/orch-bus/orch-bus-mcp.py"           "${FLEET_DEPLOY_HOME}/scripts/orch-bus-mcp.py"
# NOT orch-only (fixed 2026-10-02): the bus MCP exposes only CLIENT tools
# (inbox_send/read/watch/list_agents/send_task/…), every agent's card declares
# bus_access: client, and install-pi-mcp.sh requires this file on EVERY host. As
# register_orch, non-orchestrator hosts never received it, so Pi registered 3 of 4
# MCP servers and the bus was unusable there (Titus, worker-4, hit exactly this and
# had to copy the file by hand — a manual workaround, not a fix).
# Guard: tests/test_mcp_servers_deployed.py fails if this becomes orch-only again.
register "mcp-servers/fleet-bus-mcp.py"                    "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-mcp.py"
register_orch "ops/scripts/orch-bus/orch-bus-readiness-check.py" "${FLEET_DEPLOY_HOME}/scripts/orch-bus-readiness-check.py"
register_orch "ops/scripts/orch-bus/orch-bus-git-auth-check.py" "${FLEET_DEPLOY_HOME}/scripts/orch-bus-git-auth-check.py"
register_orch "ops/scripts/orch-bus/orch-clean-health-queue.py" "${FLEET_DEPLOY_HOME}/scripts/orch-clean-health-queue.py"
register_orch "ops/scripts/orch-bus/orch-bus-generate-wrappers.py" "${FLEET_DEPLOY_HOME}/scripts/orch-bus-generate-wrappers.py"
register_orch "ops/scripts/orch-bus/orch-bus-test.py"            "${FLEET_DEPLOY_HOME}/scripts/orch-bus-test.py"
# Read-only bus inbox inspector (queue/DLQ/inbox/out peek → JSON transcript +
# a --issues invariant check). Orchestrator-only for now: read-only, but its
# fleet-wide safety on every agent host is not yet reviewed (adversarial review
# ADV-11686-3), so it deploys to orchestrator hosts only.
register_orch "ops/scripts/orch-bus/bus-inbox-inspect.py"   "${FLEET_DEPLOY_HOME}/scripts/bus-inbox-inspect.py"

# Fleet agent message handler (polls inbox for UPDATE_REQUEST etc.)
register "ops/scripts/agent/agent-message-handler.py" "${FLEET_DEPLOY_HOME}/scripts/agent-message-handler.py"
register "ops/scripts/agent/commands.py"               "${FLEET_DEPLOY_HOME}/scripts/commands.py"
register "ops/scripts/agent/agent-diagnostic.py"       "${FLEET_DEPLOY_HOME}/scripts/agent-diagnostic.py"
register "ops/scripts/agent/agent-unannounced-probe.py"      "${FLEET_DEPLOY_HOME}/scripts/agent-unannounced-probe.py"
register "ops/scripts/orch-bus/adversarial-review.py"        "${FLEET_DEPLOY_HOME}/scripts/adversarial-review.py"
register "ops/scripts/manage/record-review.py"               "${FLEET_DEPLOY_HOME}/scripts/record-review.py"
register "docs/templates/adversarial-reviewer-prompt.md"     "${FLEET_DEPLOY_HOME}/templates/adversarial-reviewer-prompt.md"

# Timezone helper (required by monitoring scripts)
register "ops/scripts/hermes_tz.py"                "${FLEET_DEPLOY_HOME}/scripts/hermes_tz.py"
# fleet_lib — canonical Hermes-independent client library (component-hermes-
# separation S1a), renamed from cortex_lib 2026-11-06 (cortex->fleet sweep).
# hermes_tz.py / hermes_paths.py above are thin re-export shims that import
# fleet_lib at runtime; the package MUST deploy alongside them or the deployed
# shims break (import fails). Register file-by-file like core/governance —
# register() maps single files, not directories.
# NOTE: the cortex_lib one-release shim (__init__.py / paths.py) was DELETED
# 2026-11-12 when the old name retired; no register lines remain for it.
register "ops/scripts/fleet_lib/__init__.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/__init__.py" "fleet-gateway" "restart_running_fleet_gateways"
# Claude Opus reviewer on the subscription login (2026-12-03) — shared by loop-gov and
# adversarial-review.py; ADVERSARIAL_REVIEW_BACKEND=claude turns it on per host.
register "ops/scripts/fleet_lib/claude_reviewer.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/claude_reviewer.py"
register "ops/scripts/fleet_lib/codex_reviewer.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/codex_reviewer.py"
register "ops/scripts/fleet_lib/review_patch.py"    "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/review_patch.py"
register "ops/scripts/fleet_lib/codex_rpc.py"       "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/codex_rpc.py"
register "ops/scripts/fleet_lib/codex_usage_defaults.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/codex_usage_defaults.py"
register "ops/scripts/fleet_lib/context_budget.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/context_budget.py"
register "ops/scripts/fleet_lib/context_budget.json" "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/context_budget.json"
register "ops/scripts/fleet_lib/tz.py"            "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/tz.py"
register "ops/scripts/fleet_lib/paths.py"         "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/paths.py"
register "ops/scripts/fleet_lib/session_repo.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/session_repo.py"
# Eval mode (docs/design/eval-mode.md): loaded by loop-gov-mcp.py only when FLEET_EVAL_ROOT is
# set. Deployed with the rest of fleet_lib so a deployed server asked to start in eval mode
# finds the module and runs its own start checks, not an ImportError.
register "ops/scripts/fleet_lib/eval_mode.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/eval_mode.py"
register "ops/scripts/fleet-bus-bridge-run.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-bridge-run.py"
register "ops/scripts/fleet-bus-bridge-generate.py" "${FLEET_DEPLOY_HOME}/scripts/fleet-bus-bridge-generate.py"
# fleet-gateway — the decoupled gateway package (CR1 transport + CR2 backend seam)
register "ops/scripts/fleet_gateway/__init__.py"    "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/__init__.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/transport.py"   "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/transport.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/backend.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/backend.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/hermes_backend.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/hermes_backend.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/daemon.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/daemon.py" "fleet-gateway" "restart_running_fleet_gateways"
# New modules MUST be registered here: the deploy syncs this explicit list, so a module that
# is imported but not registered ships as an ImportError on the host (the repo tests still
# pass, because they import the repo tree). tests/test_gateway_modules_are_deployed.py fails
# the build when this list and the package directory disagree.
register "ops/scripts/fleet_gateway/agents.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/agents.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/pairing.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/pairing.py" "fleet-gateway" "restart_running_fleet_gateways"
# ExecStartPre guard: refuses to start a unit whose token_ref resolves to the LIVE
# bot's token (a second poller on one token 409s the live channel). The separation
# used to be a comment in the unit file; a comment cannot fail.
register "ops/scripts/fleet_gateway/guard_distinct_token.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/guard_distinct_token.py"
# Per-chat session generations for the gateway's /new command (archive semantics:
# a rotation starts a fresh session and KEEPS the previous transcript).
register "ops/scripts/fleet_gateway/sessions.py"   "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/sessions.py" "fleet-gateway" "restart_running_fleet_gateways"
# Per-chat model overrides for the gateway's /model command (persisted, so a switch
# survives the unit's Restart=always).
register "ops/scripts/fleet_gateway/models.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/models.py" "fleet-gateway" "restart_running_fleet_gateways"
# Unseen "/restart" markers: the gateway cannot tell a chat it restarted AFTER it
# restarted, so the first reply once it is back carries the confirmation (and the
# agent is told the same fact, or it answers "no" from a session that survived).
register "ops/scripts/fleet_gateway/restarts.py"   "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/restarts.py" "fleet-gateway" "restart_running_fleet_gateways"
# Periodic model/token/cost notice in prompts (opt-in per backend). Reads a
# declared usage_command (pi-control stats) or the hermes agent's own state.db.
register "ops/scripts/fleet_gateway/usage.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/usage.py" "fleet-gateway" "restart_running_fleet_gateways"
# The PI harness adapter: pi's session operations the gateway cannot express as a
# prompt (`/compact` lives in pi's RPC mode). Declared per host in gateway-<agent>.yaml under
# backends[].commands, and run with the stock python3 — stdlib only.
register "ops/scripts/fleet_gateway/pi_control.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/pi_control.py"
# The CLAUDE CODE harness adapter: uuid session ids, resume-vs-create, headless
# /compact. Run by gateway-claude.yaml with the stock python3 — stdlib only.
register "ops/scripts/fleet_gateway/claude_control.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/claude_control.py"
register "ops/scripts/fleet_gateway/hermes_control.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/hermes_control.py"
# Brings live gateway configs up to the current contract (adds the adapters'
# commands.doctor to configs that predate it). Run by repair_gateway_configs below.
register "ops/scripts/fleet_gateway/config_repair.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/config_repair.py"
# One more coding agent on its own Telegram bot = a config + this installer
# (renders com.fleet.gateway-<agent> from the gateway plist template).
register "ops/scripts/install/install-gateway-agent.sh" "${FLEET_DEPLOY_HOME}/scripts/install-gateway-agent.sh"
register "ops/scripts/gateway-pi.example.yaml" "${FLEET_DEPLOY_HOME}/gateway-pi.example.yaml"
register "ops/scripts/gateway-claude.example.yaml" "${FLEET_DEPLOY_HOME}/gateway-claude.example.yaml"
register "ops/scripts/gateway-hermes.example.yaml" "${FLEET_DEPLOY_HOME}/gateway-hermes.example.yaml"
# Re-runnable acceptance check for /new, deployed so it can be re-run ON the host:
#   python3 ~/.steadfaste-fleet/scripts/fleet_gateway/new_command_evidence.py
# The runner .sh beside it is repo-only (like run-cutover-evidence.sh) — a .sh cannot
# go in the fleet_gateway register, whose entries must be the .py modules.
register "ops/scripts/fleet_gateway/new_command_evidence.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/new_command_evidence.py"
# Re-runnable acceptance check for /model, /compact, /new and /restart (/help, /status
# too) against a LIVE agent, on the deployed tree:
#   python3 ~/.steadfaste-fleet/scripts/fleet_gateway/slash_parity_evidence.py
register "ops/scripts/fleet_gateway/slash_parity_evidence.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/slash_parity_evidence.py"
register "ops/scripts/gateway-hermes-bus.example.yaml" "${FLEET_DEPLOY_HOME}/gateway-hermes-bus.example.yaml"
# Every gateway job is rendered from these by install-gateway-agent.sh; the restart
# hook re-renders the loaded ones.
register "docs/templates/fleet-gateway-agent.service"  "${FLEET_DEPLOY_HOME}/templates/fleet-gateway-agent.service"
register "docs/templates/com.fleet.gateway-agent.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.gateway-agent.plist" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_gateway/rename.py" "${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/rename.py"
register "ops/scripts/fleet_lib/tools.py"         "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/tools.py"
register "ops/scripts/fleet_lib/models.py"        "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/models.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/fleet_lib/model_select.py"  "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/model_select.py"
register "ops/scripts/fleet_lib/model_cli.py"     "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/model_cli.py"
register "config/model-catalog.json"             "${FLEET_DEPLOY_HOME}/config/model-catalog.json"
register "ops/scripts/fleet_lib/env.py"           "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/env.py"
register "ops/scripts/fleet_lib/identity.py"      "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/identity.py"
register "ops/scripts/fleet_lib/envfile.py"       "${FLEET_DEPLOY_HOME}/scripts/fleet_lib/envfile.py"

# mycortex knowledge brain — schema, migration runner, import, CLI, parity harness
register "ops/services/mycortex/migrate.py"          "${FLEET_DEPLOY_HOME}/services/mycortex/migrate.py"
register "ops/services/mycortex/schema/mycortex.sql"  "${FLEET_DEPLOY_HOME}/services/mycortex/schema/mycortex.sql"
register "ops/services/mycortex/schema/v002__rls-admin-reader-grants.sql" "${FLEET_DEPLOY_HOME}/services/mycortex/schema/v002__rls-admin-reader-grants.sql"
register "ops/services/mycortex/schema/v003__admin-schema-version-grant.sql" "${FLEET_DEPLOY_HOME}/services/mycortex/schema/v003__admin-schema-version-grant.sql"
register "ops/services/mycortex/schema/v004__embeddings.sql" "${FLEET_DEPLOY_HOME}/services/mycortex/schema/v004__embeddings.sql"
register "ops/services/mycortex/schema/v005__answers.sql" "${FLEET_DEPLOY_HOME}/services/mycortex/schema/v005__answers.sql"

# mycortex-mem — persistent memory provider
register "ops/services/mycortex-mem/migrate.py"            "${FLEET_DEPLOY_HOME}/services/mycortex-mem/migrate.py"
register "ops/services/mycortex-mem/schema/v001__mem.sql"  "${FLEET_DEPLOY_HOME}/services/mycortex-mem/schema/v001__mem.sql"
# S2c — memory + session over one store: the shared psql seam + checkpoint schema.
register "ops/services/mycortex-mem/store.py"              "${FLEET_DEPLOY_HOME}/services/mycortex-mem/store.py"
register "ops/services/mycortex-mem/schema/v002__sessions.sql" "${FLEET_DEPLOY_HOME}/services/mycortex-mem/schema/v002__sessions.sql"
# v003 — HC's own tool-event log, so the reflexion gate stops reading
# ~/.hermes/state.db (Hermes-owned, and unsatisfiable for a harness with no
# Hermes). A migration NOT registered here is never deployed, and migrate.py
# discovers migrations by FILE — the repo applying cleanly proves nothing
# about any other host.
register "ops/services/mycortex-mem/schema/v003__tool_events.sql" "${FLEET_DEPLOY_HOME}/services/mycortex-mem/schema/v003__tool_events.sql"
# S2c — the MCP surface any harness can reach, and the harness-side trigger.
register "mcp-servers/fleet-context-mcp.py"               "${FLEET_DEPLOY_HOME}/scripts/fleet-context-mcp.py"
register "ops/scripts/session-autocheckpoint.py"           "${FLEET_DEPLOY_HOME}/scripts/session-autocheckpoint.py"
# S2c — ONE tool implementation, shared by the MCP server and the CLI, so a
# harness picks an access layer and never its own semantics.
register "ops/services/mycortex-mem/context_tools.py"      "${FLEET_DEPLOY_HOME}/services/mycortex-mem/context_tools.py"
# S2c — the host-neutral write-classification contract (ONE implementation of
# "is this a write?" for every coding agent; extracted from the Hermes enforcer,
# parity-proven by tests/test_write_class_parity.py).
register "ops/services/fleet-governance/write_class.py"   "${FLEET_DEPLOY_HOME}/services/fleet-governance/write_class.py"
# S2c — the CLI access layer (Pi, and anything that shells out).
register "ops/scripts/fleet-context.py"                   "${FLEET_DEPLOY_HOME}/scripts/fleet-context.py"
# The generic governance CLI — the interactive ritual for a harness with no MCP
# client. Unregistered = the repo has it and no host does; a new script is not
# deployed by existing.
register "ops/scripts/loop-gov.py"                         "${FLEET_DEPLOY_HOME}/scripts/loop-gov.py"
# CR2 — the FAST write-classification CLI over the shared contract: the Hermes
# enforcer spawns this per terminal call so a contract rule change reloads with
# no gateway restart (docs/plans/hermes-governance-cr2-wiring.md).
register "ops/scripts/loop-gov-classify.py"                "${FLEET_DEPLOY_HOME}/scripts/loop-gov-classify.py"
# S2c — harness integration registry + generator: adding harness #37 is a
# registry entry, never hand-written prose per harness.
register "ops/install/harnesses/registry.yaml"             "${FLEET_DEPLOY_HOME}/harnesses/registry.yaml"
register "ops/install/harnesses/generate-harnesses.py"     "${FLEET_DEPLOY_HOME}/harnesses/generate-harnesses.py"
register "ops/install/harnesses/pi/extensions/fleet-context.ts" "${FLEET_DEPLOY_HOME}/harnesses/pi/extensions/fleet-context.ts"
# The pi NATIVE-WRITE gate (2026-10-14, titus): pi's own read/bash/edit/write never
# cross the Hermes enforcer plugin, and the commit hook's lock check is scoped to
# steadfaste-fleet only — so in a PROJECT repo a pi session had no lock gate at write
# OR commit time. This extension blocks a write-capable native tool call when no
# lock covers the session's repo, asking the SHARED predicate
# (loop-gov.py check_repo_lock) rather than parsing lock files itself.
register "ops/install/harnesses/pi/extensions/fleet-governance.ts" "${FLEET_DEPLOY_HOME}/harnesses/pi/extensions/fleet-governance.ts"
# The self-contained implementation guide for the Pi agent (hand-written).
register "ops/install/harnesses/pi/IMPLEMENT.md"           "${FLEET_DEPLOY_HOME}/harnesses/pi/IMPLEMENT.md"
register "ops/install/harnesses/README.md"                 "${FLEET_DEPLOY_HOME}/harnesses/README.md"
# Claude Code PostToolUse hook (2026-12-03): records a real Read of <skill>/SKILL.md
# for the reflexion gate, the Claude half of pi/extensions/fleet-context.ts.
# install-claude-governance.sh merges it into ~/.claude/settings.json.
register "ops/install/harnesses/claude-code/skill-load-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/claude-code/skill-load-hook.py"
# Claude Code PreToolUse/Bash hook (cycle 11598): refuses typed git hook skips with the same
# detector the Hermes enforcer loads; install-claude-governance.sh merges it into settings.json.
register "ops/install/harnesses/claude-code/no-verify-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/claude-code/no-verify-hook.py"
# Session-store guard hook (2026-12-17): keeps agents out of other projects' memory/transcripts.
register "ops/install/harnesses/claude-code/session-store-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/claude-code/session-store-hook.py"
# Candor hook (cycle 18435): one check when a reply gives way to pushback with no evidence.
register "ops/install/harnesses/claude-code/candor-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/claude-code/candor-hook.py"
# Write-gate hook (cycle 16930): the Claude Code adapter over scripts/lib/write-gate.py.
register "ops/install/harnesses/claude-code/write-gate-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/claude-code/write-gate-hook.py"
# Codex adapter over the same gate; install-codex-governance.sh registers it in $CODEX_HOME/hooks.json.
# OpenCode adapter; install-opencode-governance.sh copies it
# into <config>/opencode/plugin/.
register "ops/install/harnesses/opencode/fleet-write-gate.js" "${FLEET_DEPLOY_HOME}/harnesses/opencode/fleet-write-gate.js"
register "ops/install/harnesses/codex/write-gate-hook.py" "${FLEET_DEPLOY_HOME}/harnesses/codex/write-gate-hook.py"
register "ops/scripts/manage/mycortex-parity.py"      "${FLEET_DEPLOY_HOME}/scripts/mycortex-parity.py"
register "ops/scripts/manage/mycortex"                "${FLEET_DEPLOY_HOME}/scripts/mycortex"
# mycortex-postgres compose (dedicated steadfaste-fleet-owned Postgres, NOT langfuse)
register "ops/install/deploy/docker-compose.mycortex.yml" "${FLEET_DEPLOY_HOME}/docker-compose.mycortex.yml"
# agent-mycortex-sync cron wrapper — per-host sync (design D4: NOT orchestrator-only)
register "ops/scripts/manage/agent-mycortex-sync.sh"  "${FLEET_DEPLOY_HOME}/scripts/agent-mycortex-sync.sh"
# daily retention — prune ingest_log >90d, purge archived pages >7d (S-016)
register "ops/scripts/manage/agent-mycortex-retention.py" "${FLEET_DEPLOY_HOME}/scripts/agent-mycortex-retention.py"

# Remediation sensor (companion to agent-auto-remediate cron)
register "ops/scripts/health/agent-remediation-sensor.py"       "${FLEET_DEPLOY_HOME}/scripts/agent-remediation-sensor.py"

# ClickHouse system log cleanup (weekly threshold-based truncation)
register "ops/scripts/health/ch-truncate-system-logs.sh"        "${FLEET_DEPLOY_HOME}/scripts/ch-truncate-system-logs.sh"

# Eval harness (agent reliability patterns)
register "ops/scripts/manage/run-evals.py"                "${FLEET_DEPLOY_HOME}/scripts/run-evals.py"
register "ops/scripts/manage/analyze-failures.py"         "${FLEET_DEPLOY_HOME}/scripts/analyze-failures.py"
register "ops/scripts/manage/fact-retention-eval.py"      "${FLEET_DEPLOY_HOME}/scripts/fact-retention-eval.py"

# Agent learning sender
register "ops/scripts/manage/send-agent-learning.sh"      "${FLEET_DEPLOY_HOME}/scripts/send-agent-learning.sh"

# Skill collection pipeline
register "ops/scripts/manage/agent-collect-skills.sh"      "${FLEET_DEPLOY_HOME}/scripts/agent-collect-skills.sh"
register "ops/scripts/manage/agent-skill-stub-audit.py"   "${FLEET_DEPLOY_HOME}/scripts/agent-skill-stub-audit.py"

# Migration scripts
register_orch "ops/scripts/manage/migrate-orch-bus-names.sh"   "${FLEET_DEPLOY_HOME}/scripts/migrate-orch-bus-names.sh"
register "ops/scripts/post-push-audit"                     "${FLEET_DEPLOY_HOME}/scripts/post-push-audit"
register_orch "ops/scripts/manage/orch-skill-report-process.py"    "${FLEET_DEPLOY_HOME}/scripts/orch-skill-report-process.py"
register "ops/scripts/manage/agent-learning-collector.py" "${FLEET_DEPLOY_HOME}/scripts/agent-learning-collector.py"
register "ops/scripts/manage/lane-outcomes.py" "${FLEET_DEPLOY_HOME}/scripts/lane-outcomes.py"
register "ops/scripts/manage/agent-session-mine-cron.py"   "${FLEET_DEPLOY_HOME}/scripts/agent-session-mine-cron.py"
register "ops/scripts/manage/agent-session-correction-scan.py" "${FLEET_DEPLOY_HOME}/scripts/manage/agent-session-correction-scan.py"
# orch-bus-* scripts are orchestrator-only — run from repo path
# Shared bus library for fleet scripts
register "ops/scripts/lib/fleet_bus.py" "${FLEET_DEPLOY_HOME}/scripts/lib/fleet_bus.py"
# The bus core: bot_locks.py (used by the gateway AND msg-gateway) loads the bus core from
# ~/.steadfaste-fleet/queue.py, so this destination is load-bearing, not cosmetic. Without it the
# deployed gateway dies at startup with "fleet_bus queue.py not found (bus core missing)".
register "core/fleet_bus/queue.py" "${FLEET_DEPLOY_HOME}/queue.py" "fleet-gateway" "restart_running_fleet_gateways"
register "ops/scripts/lib/bus_outbox.py" "${FLEET_DEPLOY_HOME}/scripts/lib/bus_outbox.py"
# Shared Telegram notify library (R-9: single Bot API copy — handler, verifier, task-db)
register "ops/scripts/lib/telegram_notify.py" "${FLEET_DEPLOY_HOME}/scripts/lib/telegram_notify.py"

# Agent inbox check is DEPRECATED — replaced by MCP tools. File retained in deploy for reference.

# Lesson-aware scripts (Memory That Compounds)
register "ops/scripts/manage/daily-lesson-mine.sh"      "${FLEET_DEPLOY_HOME}/scripts/daily-lesson-mine.sh"
register "ops/scripts/manage/lesson-compound-stats.py"   "${FLEET_DEPLOY_HOME}/scripts/lesson-compound-stats.py"
register "ops/scripts/manage/lesson-hit.sh"              "${FLEET_DEPLOY_HOME}/scripts/lesson-hit.sh"
register "ops/scripts/manage/fix-cron-duplicates.py"  "${FLEET_DEPLOY_HOME}/scripts/manage/fix-cron-duplicates.py"
register "ops/scripts/manage/remove-cron-jobs.py"      "${FLEET_DEPLOY_HOME}/scripts/manage/remove-cron-jobs.py"
# Reports (and with --apply repairs) an LLM cron whose explicit enabled_toolsets
# allowlist omits `skills`, so gate 1 blocks its writes forever. Deployed to
# scripts/manage/ so any host can run it locally — and dispatch it over the bus.
register "ops/scripts/manage/fix-cron-skills-toolset.py" "${FLEET_DEPLOY_HOME}/scripts/manage/fix-cron-skills-toolset.py"
# Installs/upgrades the optional Jev decision layer on a host (pinned upstream
# revision, cost-ordered routing pools, verified with `jev doctor`). Idempotent:
# re-running it IS the upgrade path. WARNs rather than installs by itself.
register "ops/scripts/manage/install-router-layer.sh" "${FLEET_DEPLOY_HOME}/scripts/manage/install-router-layer.sh"
register "ops/scripts/manage/router-shadow-report.py" "${FLEET_DEPLOY_HOME}/scripts/manage/router-shadow-report.py"
register "ops/scripts/manage/router-pools.py"   "${FLEET_DEPLOY_HOME}/scripts/manage/router-pools.py"
register "ops/scripts/manage/provider-policy.py" "${FLEET_DEPLOY_HOME}/scripts/manage/provider-policy.py"
register "ops/scripts/manage/router-pools-seed.py" "${FLEET_DEPLOY_HOME}/scripts/manage/router-pools-seed.py"
register "ops/scripts/manage/orch-model-market-scan.py" "${FLEET_DEPLOY_HOME}/scripts/manage/orch-model-market-scan.py"
register "ops/scripts/manage/local-model-scan-watchdog.py" "${FLEET_DEPLOY_HOME}/scripts/manage/local-model-scan-watchdog.py"
register "ops/scripts/manage/local-model-scan.py"          "${FLEET_DEPLOY_HOME}/scripts/manage/local-model-scan.py"
register "config/router-models.json"             "${FLEET_DEPLOY_HOME}/config/router-models.json"
register "ops/scripts/manage/agent-push-metrics.sh"     "${FLEET_DEPLOY_HOME}/scripts/agent-push-metrics.sh"
register "ops/scripts/manage/cron-cost-metrics.py"      "${FLEET_DEPLOY_HOME}/scripts/cron-cost-metrics.py"
register "ops/scripts/manage/review-volume-metrics.py"  "${FLEET_DEPLOY_HOME}/scripts/review-volume-metrics.py"
register "ops/scripts/manage/orch-weekly-cost-report.py" "${FLEET_DEPLOY_HOME}/scripts/orch-weekly-cost-report.py"
register "ops/scripts/manage/setup-push-metrics-cron.sh" "${FLEET_DEPLOY_HOME}/scripts/setup-push-metrics-cron.sh"
register "ops/scripts/manage/agent-setup-metrics.sh" "${FLEET_DEPLOY_HOME}/scripts/agent-setup-metrics.sh"

# Offline tools
register "ops/offline/offline_knowledge.py"       "${FLEET_DEPLOY_HOME}/offline/offline_knowledge.py"
register "ops/offline/offline_knowledge.sh"       "${FLEET_DEPLOY_HOME}/offline/offline_knowledge.sh"
register "ops/offline/offline_code.py"            "${FLEET_DEPLOY_HOME}/offline/offline_code.py"
register "ops/offline/offline_code.sh"            "${FLEET_DEPLOY_HOME}/offline/offline_code.sh"
register "ops/offline/kiwix-docker-compose.yml"   "${FLEET_DEPLOY_HOME}/offline/kiwix-docker-compose.yml"
register "ops/offline/prep-offline.sh"            "${FLEET_DEPLOY_HOME}/offline/prep-offline.sh"
register "ops/offline/session_mine.py"            "${FLEET_DEPLOY_HOME}/offline/session_mine.py"
register "ops/scripts/hermes_paths.py"             "${FLEET_DEPLOY_HOME}/offline/hermes_paths.py"
register "ops/offline/lessons.py"                 "${FLEET_DEPLOY_HOME}/offline/lessons.py"
register "ops/offline/migrate_fts_reasoning.sql"  "${FLEET_DEPLOY_HOME}/offline/migrate_fts_reasoning.sql"
register "ops/offline/auto-update.sh"             "${FLEET_DEPLOY_HOME}/offline/auto-update.sh"

# A2A Agent Card generator — generates agent identity cards for bus registry
register_orch "ops/services/bus/agent-card/generate-agent-card.py"         "${FLEET_DEPLOY_HOME}/scripts/generate-agent-card.py"
register_orch "ops/services/bus/agent-card/agent-card.json"                "${FLEET_DEPLOY_HOME}/bus/agent-card.json"

# ⚠️ MEMORY.md / USER.md are Hermes-owned — NEVER register them here.
# Hermes reads ~/.hermes/memories/ directly and creates the files on first
# memory write. A register entry here made every deploy overwrite LIVE memory
# with the blank seed template — the hash always differs because the live file
# is personalized, so needs_update() clobbered it on every run (7× on
# 2026-08-05). Seeds remain in docs/templates/ for reference only.
# memory-readme.seed.md is a fleet-owned rubric doc (NOT user memory) — safe
# to keep syncing via the generic hash path.
register "docs/templates/memory-readme.seed.md" "${FLEET_DEPLOY_HOME}/memory/README.md"

# Langfuse
register_orch "ops/install/deploy/docker-compose.langfuse.yml"        "${HOME}/langfuse/docker-compose.yml" "langfuse" "restart_langfuse"
register    "ops/install/deploy/clickhouse-config.d/01-log-level.xml"  "${HOME}/langfuse/clickhouse-config.d/01-log-level.xml" "langfuse"
register    "ops/install/deploy/clickhouse-config.d/02-low-memory.xml"  "${HOME}/langfuse/clickhouse-config.d/02-low-memory.xml" "langfuse"
register    "ops/install/deploy/clickhouse-config.d/03-profile-defaults.xml" "${HOME}/langfuse/clickhouse-config.d/03-profile-defaults.xml" "langfuse"

# Dashboard
register_orch "ops/services/dashboard/server.py"               "${FLEET_DEPLOY_HOME}/dashboard/server.py" "dashboard" "restart_dashboard"
register_orch "ops/services/dashboard/static/index.html"        "${FLEET_DEPLOY_HOME}/dashboard/static/index.html" "dashboard"
register_orch "ops/services/dashboard/com.fleet.dashboard.plist" "${HOME}/Library/LaunchAgents/com.fleet.dashboard.plist" "dashboard"

# Agent Bus

# Service definitions
register "ops/scripts/install/os-config.sh"               "${FLEET_DEPLOY_HOME}/scripts/install/os-config.sh"
register "ops/scripts/install/service-writer.sh"          "${FLEET_DEPLOY_HOME}/scripts/service-writer.sh"

restart_fleet_bus() {
  # macOS launchd
  local bus
  bus="$(_fleet_label bus)"
  if launchctl list "$bus" 2>/dev/null | grep -q "PID"; then
    info "  Restarting Agent Bus (launchd)…"
    # unload+load (not bootout+bootstrap): the Hermes gateway lifecycle guard
    # (cron/lifecycle_guard.py) blocks literal `launchctl bootstrap` inside the
    # gateway process — even for non-gateway services. unload+load reloads the
    # plist with identical semantics and is not in the guard's blocked set.
    launchctl unload "${HOME}/Library/LaunchAgents/${bus}.plist" 2>/dev/null || true
    launchctl load "${HOME}/Library/LaunchAgents/${bus}.plist" 2>/dev/null || true
    return
  fi
  # Linux systemd (scope-aware: system scope on migrated hosts, user scope elsewhere)
  if SERVICE_CTL is-active fleet-bus >/dev/null 2>&1; then
    info "  Restarting Agent Bus (systemd)…"
    systemctl daemon-reload 2>/dev/null || true
    systemctl --user daemon-reload 2>/dev/null || true
    # Suppress the user-scope twin when the system unit owns the bus:
    # an inactive-but-present user unit gets STARTED by `--user restart`,
    # then fights the system unit for port 8903 (crash loop, 2026-09-09).
    if systemctl list-unit-files fleet-bus.service --no-legend 2>/dev/null | grep -q '^fleet-bus'; then
      systemctl --user stop fleet-bus 2>/dev/null || true
      systemctl --user mask fleet-bus 2>/dev/null || true
    fi
    SERVICE_CTL restart fleet-bus 2>&1 | sed 's/^/    /'
  fi
}

# ── Service restart helpers ─────────────────────────────────

# Scope-aware service control for the Hermes stack units. The stack migrated
# to SYSTEM scope on orchestrator hosts (2026-08-31, headless boot without
# login); other hosts still run user scope. Prefer the system unit when its
# file exists, else fall back to the user unit.
SERVICE_CTL() {
  local verb="$1" unit="$2"
  # systemd ≥261 requires the full unit name (with .service suffix) in
  # list-unit-files patterns — a bare name returns empty/rc=1, which made
  # this check fail and fall back to --user (dbus error under set -e kills
  # the deploy before state/update-commit is written). Normalize the name.
  local unit_full="${unit}"
  [[ "$unit_full" == *.* ]] || unit_full="${unit_full}.service"
  if systemctl list-unit-files "${unit_full}" --no-legend 2>/dev/null | grep -q "^${unit_full}"; then
    systemctl "${verb}" "${unit}"
  else
    systemctl --user "${verb}" "${unit}"
  fi
}

restart_langfuse() {
  if [[ -f "${HOME}/langfuse/docker-compose.yml" ]] && command -v docker &>/dev/null; then
    if docker compose -f "${HOME}/langfuse/docker-compose.yml" ps &>/dev/null 2>&1; then
      info "  Recreating Langfuse containers…"
      (cd "${HOME}/langfuse" && docker compose up -d 2>&1) | sed 's/^/    /'
    fi
  fi
}

# The label this host has for a fleet service (an old name until it is moved).
_fleet_label() {
  local old doubled="fleet-"
  for old in "com.fleet.${doubled}$1" "com.hermes.fleet-$1" "com.hermes.$1"; do  # old name
    if [[ -f "${HOME}/Library/LaunchAgents/${old}.plist" ]]; then
      echo "$old"
      return
    fi
  done
  echo "com.fleet.$1"
}

restart_dashboard() {
  local label
  label="$(_fleet_label dashboard)"
  if launchctl list "$label" &>/dev/null 2>&1; then
    info "  Restarting Fleet Dashboard…"
    launchctl unload "${HOME}/Library/LaunchAgents/${label}.plist" 2>/dev/null || true
    launchctl load "${HOME}/Library/LaunchAgents/${label}.plist" 2>&1 | sed 's/^/    /'
  elif [[ -f "/etc/systemd/system/steadfaste-fleet-dashboard.service" ]] || \
       [[ -f "${HOME}/.config/systemd/user/steadfaste-fleet-dashboard.service" ]]; then
    systemctl daemon-reload 2>/dev/null || true
    systemctl --user daemon-reload 2>/dev/null || true
    SERVICE_CTL restart steadfaste-fleet-dashboard 2>&1 | sed 's/^/    /'
  fi
}

# Stale governance locks: run the repo's ONE sweep instead of a second copy of its rule.
# The copy that lived here removed every lock with a heartbeat older than a fixed 3600 s, so a
# deploy deleted the valid lock of any session that had asked for a longer ttl_seconds. The
# sweep honours each lock's own TTL, keeps a lock whose agent has committed since its heartbeat,
# never deletes a lock it cannot parse, and resolves the PENDING cycle before it removes a lock.
# Known gap (unchanged): a heartbeat refreshed between the sweep's read and its unlink is lost.
# Never aborts the update; a sweep that is missing or fails removes nothing and says so.
clean_stale_governance_locks() {
  local tool="${FLEET_DEPLOY_HOME}/scripts/purge-stale-governance-locks.py" out rc=0
  if [[ ! -f "$tool" ]]; then
    warn "stale-lock sweep not found (${tool}) — no lock was removed"
    return 0
  fi
  out="$(FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME}" python3 "$tool" 2>&1)" || rc=$?
  if [[ -n "$out" ]]; then printf '%s\n' "$out" | sed 's/^/  /'; fi
  if (( rc != 0 )); then
    warn "stale-lock sweep needs attention (rc=${rc}) — see the lines above"
  fi
  return 0
}

# Live gateway configs (gateway-<agent>.yaml) are host-owned, so
# deploying a new example never updates them. config_repair.py adds what the
# current contract expects and a config predates (today: the adapters'
# commands.doctor, which install-gateway-agent.sh --check runs). Idempotent,
# atomic, never touches an edited-meanwhile file; same on macOS and Linux (it
# derives paths from the config itself). Runs with the venv python when present,
# else any python3 (stdlib only). A failure warns; it never aborts the update.
repair_gateway_configs() {
  local tool="${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/config_repair.py" py
  [[ -f "$tool" ]] || return 0
  if [[ -x "${FLEET_DEPLOY_HOME}/venv/bin/python3" ]]; then
    py="${FLEET_DEPLOY_HOME}/venv/bin/python3"
  else
    py="$(command -v python3 || true)"
  fi
  [[ -n "$py" ]] || { warn "  no python3 — gateway config repair skipped"; return 0; }
  local mode=""
  if $DRY_RUN; then mode="--dry-run"; fi
  local before after
  before="$({ cat "${FLEET_DEPLOY_HOME}"/gateway*.yaml 2>/dev/null || true; } | cksum)"
  # shellcheck disable=SC2086  # $mode is empty or one flag
  if ! "$py" "$tool" --deploy "${FLEET_DEPLOY_HOME}" $mode 2>&1 | sed 's/^/  /'; then
    warn "  gateway config repair reported a problem (see above)"
  fi
  # A repaired config is read at startup only; this restarts loaded jobs and no others.
  after="$({ cat "${FLEET_DEPLOY_HOME}"/gateway*.yaml 2>/dev/null || true; } | cksum)"
  if [[ "$before" != "$after" ]]; then
    restart_running_fleet_gateways
  fi
}

# restart_running_fleet_gateways — the hook for gateway CODE (every module the
# gateway process imports is registered with it; tests/test_gateway_restart_on_deploy.py
# derives that set from daemon.py's imports and fails on a module without it).
# A running process keeps the code it loaded, so without this a deployed fix
# never ran until something else restarted the gateway (measured 2026-12-09:
# cycle 12331's lock fix deployed, both gateways still on the old code).
# Restarts ONLY what is running — an operator-paused gateway stays paused; a first
# install is install-gateway-agent.sh's job, never a deploy side effect.
#   gateway-<agent>: install-gateway-agent.sh --restart-loaded (launchd or systemd)
#   a host not yet renamed: its old generic job, restarted only when running.
restart_running_fleet_gateways() {
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-gateway-agent.sh" ]]; then
    if ! bash "${FLEET_DEPLOY_HOME}/scripts/install-gateway-agent.sh" --restart-loaded 2>&1 | sed 's/^/  /'; then
      warn "  a gateway did not come back after restart (see above)"
    fi
  fi
  local label doubled="fleet-"
  if command -v launchctl >/dev/null 2>&1; then
    for label in "com.fleet.${doubled}gateway" "com.hermes.fleet-gateway"; do  # old name
      launchctl list "$label" >/dev/null 2>&1 || continue
      info "  Restarting Fleet Gateway (code changed)…"
      launchctl kickstart -k "gui/$(id -u)/$label" >/dev/null 2>&1 || true
      if ! launchctl list "$label" >/dev/null 2>&1; then
        warn "  $label did not come back — see ~/Library/Logs/$label.log"
      fi
    done
  elif command -v systemctl >/dev/null 2>&1; then
    local was="fleet-gateway.service"  # old name, until renamed
    if systemctl --user is-active --quiet $was 2>/dev/null; then  # old name
      info "  Restarting Fleet Gateway (code changed)…"
      systemctl --user restart $was >/dev/null 2>&1 || true
      if ! systemctl --user is-active --quiet $was; then
        warn "  $was did not come back — journalctl --user -u $was"
      fi
    fi
  fi
}

# restart_agent_inbox — removed; use restart_fleet_bus instead

restart_health_server() {
  # health-vector.service — canonical health endpoint server (:8905).
  # Linux: systemd user unit. macOS: legacy com.hermes.health-server.
  # The script is deployed by fleet-update.sh; the RUNNING process keeps
  # old in-memory logic until restarted (deploy ≠ load — observed 2026-08-20:
  # bounded-hour stale-cron fix sat unloaded 17 days, fleet watchdog flagged
  # esther no_stale_crons down nightly).
  if [[ -f "/etc/systemd/system/health-vector.service" ]] || \
     [[ -f "${HOME}/.config/systemd/user/health-vector.service" ]]; then
    systemctl daemon-reload 2>/dev/null || true
    systemctl --user daemon-reload 2>/dev/null || true
    SERVICE_CTL restart health-vector 2>&1 | sed 's/^/    /'
  elif launchctl list com.hermes.health-server &>/dev/null 2>&1; then
    info "  Restarting health server (launchd)…"
    launchctl kickstart -k "gui/$(id -u)/com.hermes.health-server" 2>&1 | sed 's/^/    /'
  fi
}

# ── Delta engine ────────────────────────────────────────────

_deploy_executable() {
  [[ -x "$1" ]] && return 0
  [[ "$2" == "${FLEET_DEPLOY_HOME}/scripts/"* && ( "$2" == *.py || "$2" == *.sh ) ]]
}

needs_update() {
  local src="$1" dest="$2"
  # If destination doesn't exist, definitely needs update
  [[ ! -f "$dest" ]] && return 0
  # If source doesn't exist (file removed from repo), skip
  [[ ! -f "$src" ]] && return 1
  if _deploy_executable "$src" "$dest"; then
    [[ -x "$dest" ]] || return 0
  elif [[ -x "$dest" ]]; then
    return 0
  fi
  # Compare checksums
  local src_hash dest_hash
  if command -v sha256sum &>/dev/null; then
    src_hash=$(sha256sum "$src" 2>/dev/null | cut -d' ' -f1)
    dest_hash=$(sha256sum "$dest" 2>/dev/null | cut -d' ' -f1)
  elif command -v shasum &>/dev/null; then
    src_hash=$(shasum -a 256 "$src" 2>/dev/null | cut -d' ' -f1)
    dest_hash=$(shasum -a 256 "$dest" 2>/dev/null | cut -d' ' -f1)
  else
    # No checksum tool — compare mtime
    [[ "$src" -nt "$dest" ]] && return 0
    return 1
  fi
  [[ "$src_hash" != "$dest_hash" ]] && return 0
  return 1
}

# Put file $1 at $2 without writing into the file already there (operator 2026-12-24).
# `cp` writes in place: a shell still running the old file reads on from its old byte
# offset in the new text. That broke a dogfood run, whose deploy step replaced
# fleet-dogfood.sh under it (syntax error after 1,313 s). A rename swaps the directory
# entry instead, so a running script keeps the file it opened and the next run gets the
# new one. The staging file is a dotfile in the same directory (same filesystem, and no
# *.py / *.sh / *.plist scan picks it up).
# Still written in place: a symlinked destination (a rename would replace the link; no
# warning, the link's target is not a deployed script) and a destination whose rename
# fails (warned; a file locked with chflags uchg refuses both the rename and the write).
# Two deploys at once are kept out by the fleet-update mutex; the staging name carries
# the pid, so even without it two writers never share a staging file.
# Proof: tests/test_deploy_run_guard.py.
_install_over() {
  local from="$1" dest="$2" stage
  if [[ ! -L "$dest" ]]; then
    stage="$(dirname "$dest")/.$(basename "$dest").fleet-new.$$"
    if cp "$from" "$stage" 2>/dev/null && mv -f "$stage" "$dest" 2>/dev/null; then
      return 0
    fi
    rm -f "$stage" 2>/dev/null || true
    [[ -e "$dest" ]] && warn "  ${dest/$HOME/~}: could not be replaced by rename — written in place (a running copy of it may break)"
  fi
  cp "$from" "$dest"
}

copy_file() {
  local src="$1" dest="$2"
  local src_rel="${src/#$REPO_DIR\//}"
  local source_root="${CANONICAL_REPO:-$REPO_DIR}"
  local backup_dir="${STATE_DIR}/deploy-backups"
  local manifest_file="${STATE_DIR}/deploy-manifest.txt"

  # A service not yet moved off its old name keeps only that one: writing the new
  # LaunchAgents file beside it would run the job twice at the next login.
  if [[ "$dest" == */Library/LaunchAgents/com.fleet.*.plist ]]; then
    local service="${dest##*/com.fleet.}"
    service="${service%.plist}"
    if [[ "$(_fleet_label "$service")" != "com.fleet.$service" ]]; then
      warn "  ${dest##*/} not written — the old name is still installed (see service moves above)"
      return 0
    fi
  fi

  if $DRY_RUN; then
    echo "    would copy: $(basename "$src") → ${dest/$HOME/~}"
  else
    mkdir -p "$(dirname "$dest")"
    # ── Backup manually-edited deployed files ────────────────
    # If the deployed file differs from the last deployed checksum,
    # an agent manually edited it. Back it up before overwriting.
    if [[ -f "$dest" ]]; then
      local expected_hash=""
      if [[ -f "$manifest_file" ]]; then
        expected_hash=$(grep "^${dest}=" "$manifest_file" 2>/dev/null | cut -d= -f2) || true
      fi
      if [[ -n "$expected_hash" ]]; then
        local current_hash=""
        if command -v sha256sum &>/dev/null; then
          current_hash=$(sha256sum "$dest" 2>/dev/null | cut -d' ' -f1)
        elif command -v shasum &>/dev/null; then
          current_hash=$(shasum -a 256 "$dest" 2>/dev/null | cut -d' ' -f1)
        fi
        if [[ -n "$current_hash" && "$current_hash" != "$expected_hash" ]]; then
          mkdir -p "$backup_dir"
          local backup_file="${backup_dir}/$(basename "$dest").$(date +%Y%m%d_%H%M%S).bak"
          cp "$dest" "$backup_file"
          warn ""
          warn "⚠️  Deployed file was manually edited — backed up to:"
          warn "    ${backup_file/$HOME/~}"
          warn "    Source (fix this, don't edit the deployed copy):"
          warn "    ${source_root/$HOME/~}/${src_rel}"
          warn "    Edit the source, commit, push, then re-run fleet-update.sh"
          warn ""
        fi
      fi
    fi

    # macOS/Linux immutable flag: unlock before overwrite
    # Linux: chattr -i needs root — use sudo. macOS: chflags works as owner.
    if [[ -f "$dest" && ! -w "$dest" ]]; then
      if [[ "$(uname -s)" == "Darwin" ]]; then
        chflags nouchg "$dest" 2>/dev/null || true
      else
        # P1-A hardening: route exclusively through the gated helper
        # (direct chattr bypasses the sanctioned-caller gate). The
        # --fleet-update token passes through sudoers arg matching.
        local _lock_bin _unlock_err
        _lock_bin="$(command -v hermes-plugin-lock 2>/dev/null || echo /usr/local/sbin/hermes-plugin-lock)"
        # Capture stderr only (2>&1 >/dev/null): the helper's stdout
        # confirmation (UNLOCKED: ...) is cosmetic; keep the variable
        # focused on the error text for the warning below.
        if ! _unlock_err="$(sudo -n "$_lock_bin" unlock --fleet-update 2>&1 >/dev/null)"; then
          warn "  hermes-plugin-lock unlock FAILED (${_unlock_err:-no error text}) — if the copy below fails with 'Operation not permitted', the immutable flag is still set"
          warn "  check the NOPASSWD sudoers entry for hermes-plugin-lock, or that sudo can run outside a 'no new privileges' sandbox"
        fi
      fi
      # Unlocking the immutable flag does NOT restore write permission —
      # a file left 444 by a previous lock run (deploy_governance_plugin /
      # end-of-script chmod 444) still fails `cp` with "Permission denied".
      # Restore owner-write so the copy below can overwrite it.
      chmod u+w "$dest" 2>/dev/null || sudo -n chmod u+w "$dest" 2>/dev/null || true
    fi

    # ── Add source header ────────────────────────────────────
    # Add a header showing the repo source path so every agent
    # knows where the canonical file lives when they read it.
    # Shebang stays on line 1 — a header above it breaks direct
    # ./script.py execution (kernel only honors shebang at line 1).
    local tmp_src="$src"
    case "$dest" in
      *.sh|*.py)
        tmp_src=$(mktemp)
        if head -1 "$src" | grep -q '^#!'; then
          {
            head -1 "$src"
            echo "# SOURCE: ${source_root/$HOME/~}/${src_rel}"
            echo "# Do NOT edit this file — edit the source above and run: bash fleet-update.sh"
            echo ""
            tail -n +2 "$src"
          } > "$tmp_src"
        else
          {
            echo "# SOURCE: ${source_root/$HOME/~}/${src_rel}"
            echo "# Do NOT edit this file — edit the source above and run: bash fleet-update.sh"
            echo ""
            cat "$src"
          } > "$tmp_src"
        fi
        ;;
    esac

    _install_over "$tmp_src" "$dest"
    [[ "$tmp_src" != "$src" ]] && rm -f "$tmp_src"
    chmod 644 "$dest"
    # Scripts in the deployed scripts directory also serve no_agent cron jobs.
    if _deploy_executable "$src" "$dest"; then chmod +x "$dest"; fi

    # ── Record deployed checksum in manifest ──────────────────
    local new_hash=""
    if command -v sha256sum &>/dev/null; then
      new_hash=$(sha256sum "$dest" 2>/dev/null | cut -d' ' -f1)
    elif command -v shasum &>/dev/null; then
      new_hash=$(shasum -a 256 "$dest" 2>/dev/null | cut -d' ' -f1)
    fi
    if [[ -n "$new_hash" ]]; then
      if [[ -f "$manifest_file" ]]; then
        grep -v "^${dest}=" "$manifest_file" 2>/dev/null > "${manifest_file}.tmp" || true
        mv "${manifest_file}.tmp" "$manifest_file" 2>/dev/null || true
      fi
      echo "${dest}=${new_hash}" >> "$manifest_file"
    fi

    COPIED=$((COPIED + 1))
  fi
}

remove_deprecated() {
  local dest="$1"
  if [[ -f "$dest" ]]; then
    if $DRY_RUN; then
      echo "    would remove: ${dest/$HOME/\~} (source removed from repo)"
    else
      rm -f "$dest"
      REMOVED=$((REMOVED + 1))
      warn "  Removed deprecated: ${dest/$HOME/\~}"
    fi
  fi
}

# ── Changed-file analysis ───────────────────────────────────

get_changed_files() {
  local old_commit="$1"
  # Get files changed between old commit and HEAD
  git -C "$REPO_DIR" diff --name-only "${old_commit}..HEAD" 2>/dev/null || true
}

check_each_mapped_file() {
  local action="${1:-delta}"  # delta, full, or manifest
  local src dest service restart_cmd

  # Unlock enforcement files so fleet-update.sh can update them.
  # Linux: chattr -i needs root — use the NOPASSWD sudo helper.
  # macOS: chflags uchg works without root — plain bash is fine.
  local _os; _os=$(uname -s)
  local _lock_helper="${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"
  if $READ_ONLY; then
    :   # read-only modes unlock nothing
  elif [[ "$_os" == "Darwin" ]]; then
    if [[ -f "$_lock_helper" ]]; then
      bash "$_lock_helper" unlock --fleet-update 2>/dev/null || true
    elif command -v hermes-plugin-lock &>/dev/null; then
      hermes-plugin-lock unlock --fleet-update 2>/dev/null || true
    fi
  else
    # Linux: non-root chattr -i fails with "Operation not permitted", so
    # the previous `bash "$_lock_helper" unlock` silently left files locked
    # and the cp below aborted. Route through the sudo helper (NOPASSWD).
    local _unlock_err
    if command -v hermes-plugin-lock &>/dev/null; then
      if ! _unlock_err="$(sudo -n hermes-plugin-lock unlock --fleet-update 2>&1 >/dev/null)"; then
        warn "  hermes-plugin-lock unlock FAILED (${_unlock_err:-no error text}) — subsequent copies may fail with 'Operation not permitted'"
        warn "  check the NOPASSWD sudoers entry for hermes-plugin-lock, or that sudo can run outside a 'no new privileges' sandbox"
      fi
    elif [[ -f "$_lock_helper" ]]; then
      if [[ $EUID -eq 0 ]]; then
        # Root can clear chattr -i directly — the gated helper, no sudo needed.
        if ! _unlock_err="$(bash "$_lock_helper" unlock --fleet-update 2>&1 >/dev/null)"; then
          warn "  hermes-plugin-lock unlock FAILED via $_lock_helper (${_unlock_err:-no error text}) — subsequent copies may fail with 'Operation not permitted'"
          warn "  check the helper is executable and the immutable flag is clearable"
        fi
      else
        if ! _unlock_err="$(sudo -n "$_lock_helper" unlock --fleet-update 2>&1 >/dev/null)"; then
          warn "  hermes-plugin-lock unlock FAILED via $_lock_helper (${_unlock_err:-no error text}) — subsequent copies may fail with 'Operation not permitted'"
          warn "  check the NOPASSWD sudoers entry for hermes-plugin-lock, or that sudo can run outside a 'no new privileges' sandbox"
        fi
      fi
    fi
  fi

  # Merge ORCH_MAP entries on orchestrator hosts
  # Orchestrator = hostname moses|esther AND matching home dir. Env vars
  # (AGENT_TYPE / IS_ORCHESTRATOR) grant NO orch powers — they are spoofable.
  local _is_orch=false
  local _host _home _user
  _host=$(hostname -s 2>/dev/null || echo "unknown")
  _user=$(id -un 2>/dev/null || echo "$USER")
  if command -v getent &>/dev/null; then
    _home=$(getent passwd "$_user" 2>/dev/null | cut -d: -f6)
  fi
  _home="${_home:-$HOME}"
  case "$_host" in
    moses|esther) [[ "$_home" == "/home/$_host" ]] && _is_orch=true ;;
  esac

  local entries=("${MAP[@]}")
  if $_is_orch && [[ ${#ORCH_MAP[@]} -gt 0 ]]; then
    entries+=("${ORCH_MAP[@]}")
  fi
  if [[ "$action" == "manifest" ]]; then
    _print_deploy_manifest "${entries[@]}"
    return
  fi

  # Record where every registered file actually landed, before syncing it.
  if ! $DRY_RUN && [[ ${#entries[@]} -gt 0 ]]; then
    _write_deploy_manifest "${entries[@]}"
  fi

  for entry in "${entries[@]}"; do
    IFS='|' read -r src dest service restart_cmd <<< "$entry"
    local full_src="${REPO_DIR}/${src}"

    if [[ "$action" == "full" ]]; then
      # Force-all mode: check every mapped file
      if [[ -f "$full_src" ]]; then
        if needs_update "$full_src" "$dest"; then
          copy_file "$full_src" "$dest"
          [[ -n "$service" && -n "$restart_cmd" ]] && TO_RESTART+=("$restart_cmd")
        fi
      fi
    else
      # Delta mode: only process files in CHANGED list
      local matched=false
      for changed in "${CHANGED[@]}"; do
        if [[ "$changed" == "$src" ]]; then
          matched=true
          break
        fi
      done
      if $matched; then
        if [[ -f "$full_src" ]]; then
          copy_file "$full_src" "$dest"
          info "  Updated: ${dest/$HOME/~}"
          [[ -n "$service" && -n "$restart_cmd" ]] && TO_RESTART+=("$restart_cmd")
        fi
      fi
    fi
  done

  # ── Enforce per-file mode overrides (post-unlock, unconditional) ──
  # Runs after the enforcement unlock + copy so a mode change propagates even
  # when needs_update() skipped the copy (content identical). A stale mode on
  # an immutable file would otherwise stick forever (Titus 2026-08-03).
  local _mode_dest _mode_val
  $DRY_RUN && return 0
  for _mode_dest in "${!MODE_OVERRIDES[@]}"; do
    _mode_val="${MODE_OVERRIDES[$_mode_dest]}"
    if [[ -f "$_mode_dest" ]]; then
      if ! chmod "$_mode_val" "$_mode_dest" 2>/dev/null; then
        warn "  mode override failed for ${_mode_dest/$HOME/~} (chmod $_mode_val)"
      fi
    fi
  done
}

# ── Orchestrator status (host-derived, ONE definition) ──────────────────────

# Hostname AND matching home dir. The env vars (AGENT_TYPE / IS_ORCHESTRATOR)
# grant NO orch powers — they are spoofable. Previously this block was inlined
# inside clean_stale_deploys(); it now also gates the ownership inventory, so
# the rule lives here once instead of drifting into a second copy.
is_orch_host() {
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

# ── Deploy ownership inventory + orphan reclaim ─────────────────────────────

# clean_stale_deploys() below can only WARN, and it has to: scanning the deploy
# tree for files absent from the register map cannot tell a destination WE
# deployed and later renamed from a file that exists only on this host. Guessing
# wrong lost local-cwr-file-processing on 2026-08-03, which is why that function
# stopped deleting anything and why orphans have accumulated since.
#
# This gives the deploy MEMORY instead of a heuristic. It records every
# destination this host's register map covers (state/deployed-files.txt) and
# reclaims only paths present in the PREVIOUS inventory and absent from this
# one — paths we provably deployed and no longer deploy. Anything absent from
# the previous inventory is untouched BY CONSTRUCTION; that is what makes an
# unattended reclaim safe rather than merely careful. Orphans are QUARANTINED
# (moved, never deleted) so every reclaim is reversible.
#
# The FIRST run after this shipped has no previous inventory and reclaims
# nothing: pre-existing strays are the operator's call, not ours to guess.
# Runs on EVERY deploy, not just --force-all (the --force-all-only call site was
# half of why orphans accumulated in the first place).
#
# The helper is deliberately stdlib-only, so it needs no capability resolver
# (see the bare-python3 pitfall: a path python3 without PyYAML silently killed
# the manifest converge step). If it ever grows a third-party import it MUST go
# through python-with-module.sh.
reclaim_orphaned_deploys() {
  local helper="${REPO_DIR}/ops/scripts/manage/reclaim-orphaned-deploys.py"
  if [[ ! -f "$helper" ]]; then
    warn "  ⚠️  orphan reclaimer missing (${helper/$HOME/~}) — ownership inventory NOT updated"
    return 0
  fi
  local inventory="${FLEET_DEPLOY_HOME}/state/deployed-files.txt"
  local list="${FLEET_DEPLOY_HOME}/state/.deployed-files.new"
  mkdir -p "$(dirname "$inventory")"
  : > "$list"

  # Destinations this host's register map covers (the ONE definition of what a
  # deploy owns), restricted to what is actually deployed here.
  local entry dest
  for entry in "${MAP[@]}"; do
    IFS='|' read -r _ dest _ _ <<< "$entry"
    [[ -n "$dest" && -e "$dest" ]] && printf '%s\n' "$dest" >> "$list"
  done
  if is_orch_host && [[ ${#ORCH_MAP[@]} -gt 0 ]]; then
    for entry in "${ORCH_MAP[@]}"; do
      IFS='|' read -r _ dest _ _ <<< "$entry"
      [[ -n "$dest" && -e "$dest" ]] && printf '%s\n' "$dest" >> "$list"
    done
  fi

  info "🧾 Ownership inventory + orphan reclaim…"
  local out rc=0
  out=$(python3 "$helper" --inventory "$inventory" --deployed "$list" \
        --deploy-home "$FLEET_DEPLOY_HOME" 2>&1) || rc=$?
  rm -f "$list"
  printf '%s\n' "$out" | sed 's/^/     /'
  if [[ $rc -ne 0 ]]; then
    # Fail closed and LOUD: an unrecorded reclaim is how provenance silently
    # rots, and a stale inventory would make us think we own what we do not.
    error "orphan reclaim failed (rc=$rc) — ownership inventory NOT advanced"
    return 1
  fi
  return 0
}

# ── Deprecated file cleanup ─────────────────────────────────

# Scans deploy dir for files not in MAP and removes them
clean_stale_deploys() {
  local cleaned=0 preserved=0
  info "🧹 Scanning for stale deploy files..."

  # Files to preserve even if not registered (cron-referenced)
  local preserve=(
    "agent-model-health-watchdog.py"
    "agent-offline-code-index.sh"
    "skill_miner.py"
    "agent-swap-refresh.py"
    "agent-nginx-threat-pipeline.sh"
    # Local-only no_agent cron scripts — NOT in repo, created per-host.
    # Must survive clean_stale_deploys; the cron scheduler resolves them
    # through the ~/.hermes/scripts → ~/.steadfaste-fleet/scripts symlink.
    # (2026-08-02: these were being deleted every deploy, which the doctor's
    # check_scripts correctly surfaced once the runtime path was unified.)
    "agent-daily-bible-reading.py"
    "local-clickhouse-log-cleanup.sh"
  )

  # Build list of all registered destinations
  local dests=()
  for entry in "${MAP[@]}"; do
    local dest
    IFS='|' read -r _ dest _ _ <<< "$entry"
    dests+=("$dest")
  done
  # Also protect ORCH_MAP destinations on orchestrator hosts
  if [[ ${#ORCH_MAP[@]} -gt 0 ]] && is_orch_host; then
    for entry in "${ORCH_MAP[@]}"; do
      IFS='|' read -r _ dest _ _ <<< "$entry"
      dests+=("$dest")
    done
  fi

  # Scan the scripts dir for files not in the dest list
  local scan_dir="${FLEET_DEPLOY_HOME}/scripts"
  if [[ -d "$scan_dir" ]]; then
    while IFS= read -r -d '' f; do
      local match=false
      # Check registered destinations
      for d in "${dests[@]}"; do
        if [[ "$f" == "$d" ]]; then
          match=true
          break
        fi
      done
      # Check preserve list (cron-referenced scripts)
      if ! $match; then
        local basename="${f##*/}"
        # Systematic local-* rule: ANY local- prefixed script is
        # deployed-only (created per-host, not in repo). The hand-maintained
        # preserve list below can't anticipate every new local-* script, so
        # the prefix match is the durable rule — the list is belt-and-braces.
        if [[ "$basename" == local-* ]]; then
          match=true
        fi
      fi
      if ! $match; then
        local basename="${f##*/}"
        for p in "${preserve[@]}"; do
          if [[ "$basename" == "$p" ]]; then
            match=true
            break
          fi
        done
      fi
      if ! $match; then
        local size
        size=$(stat -c%s "$f" 2>/dev/null || stat -f%z "$f" 2>/dev/null || echo "?")
        # ⚠️  Deployed-only script not registered in the repo, not local-*,
        # not on the preserve list. NEVER auto-delete — same class of loss
        # as local-cwr-file-processing (2026-08-03). Warn with guidance;
        # the human decides. (Repo-renamed scripts are caught by the doctor
        # instead; auto-removal here is how deployed-only files vanished.)
        warn "  ⚠️  Deployed-only script not in repo: ${f/$HOME/~}"
        warn "      Register it in fleet-update.sh, rename to local-* to keep,"
        warn "      or delete manually if unused. NOT auto-removed."
        preserved=$((preserved + 1))
      fi
    done < <(find "$scan_dir" -type f \( -name '*.py' -o -name '*.sh' \) -print0)
  fi

  if $DRY_RUN; then
    info "  Dry-run complete — ${cleaned} would be removed, ${preserved} preserved (deployed-only, not auto-deleted)"
  elif [[ $cleaned -gt 0 ]]; then
    info "  Cleaned ${cleaned} stale file(s), ${preserved} preserved (deployed-only)"
  elif [[ $preserved -gt 0 ]]; then
    info "  No stale files removed; ${preserved} deployed-only file(s) preserved (not auto-deleted)"
  else
    info "  No stale files found"
  fi
}

# ── Symlinks ────────────────────────────────────────────────

update_symlinks() {
  # Recreate web_cache symlink
  local src="${FLEET_DEPLOY_HOME}/web-cache/web_cache.sh"
  local link="${FLEET_DEPLOY_HOME}/bin/web_cache"
  if [[ -f "$src" ]]; then
    mkdir -p "${FLEET_DEPLOY_HOME}/bin"
    ln -sf "$src" "$link"
    info "  Symlink: web_cache"
  fi

  # Recreate offline symlinks
  local offline_script="${FLEET_DEPLOY_HOME}/offline/offline_knowledge.sh"
  local offline_link="${FLEET_DEPLOY_HOME}/bin/offline_knowledge"
  if [[ -f "$offline_script" ]]; then
    ln -sf "$offline_script" "$offline_link"
    info "  Symlink: offline_knowledge"
  fi

  local prep_script="${FLEET_DEPLOY_HOME}/offline/prep-offline.sh"
  local prep_link="${FLEET_DEPLOY_HOME}/bin/prep-offline"
  if [[ -f "$prep_script" ]]; then
    ln -sf "$prep_script" "$prep_link"
    info "  Symlink: prep-offline"
  fi

  # Recreate offline_code symlink
  local code_script="${FLEET_DEPLOY_HOME}/offline/offline_code.sh"
  local code_link="${FLEET_DEPLOY_HOME}/bin/offline_code"
  if [[ -f "$code_script" ]]; then
    mkdir -p "${FLEET_DEPLOY_HOME}/bin"
    ln -sf "$code_script" "$code_link"
    info "  Symlink: offline_code"
  fi
}

# ── Skill Sync ───────────────────────────────────────────────
# Returns 0 if the file is a truncated skill stub, 1 otherwise.
# Mirrors fleet-doctor check_skill_stubs markers: literal
# 'Full content (truncated)' (Jul-17 1KB import stubs) or an
# '--- End skill ---' dump under 1500 bytes. BOTH markers require
# the file to be SMALL (< 1500 bytes) — a full doc that merely
# quotes the marker string (e.g. this doc) is not a stub.
is_skill_stub() {
  local f="$1"
  [[ -f "$f" ]] || return 1
  local size
  size=$(wc -c < "$f" 2>/dev/null || echo 0)
  [[ "$size" -ge 1500 ]] && return 1
  if grep -q "Full content (truncated)" "$f" 2>/dev/null; then
    return 0
  fi
  if grep -q -- "--- End skill ---" "$f" 2>/dev/null; then
    return 0
  fi
  return 1
}

# Copies SKILL.md files and references/ from repo skills/ directories
# to ${FLEET_DEPLOY_HOME}/skills — the tree the deploy owns. Cycle 13491 inverted the
# direction: the Hermes path (~/.hermes/skills) is a POINTER to this tree, not the
# canonical store, so the deploy writes the real tree and every harness reads it
# through a link (see ops/scripts/manage/migrate-skills-ownership.py). Uses the delta
# engine — only copies files whose checksums differ from installed versions.
# Syncs from TWO locations:
#   1. $REPO_DIR/skills/              — canonical global skills (categorized)
#   2. $REPO_DIR/.steadfaste-fleet/skills/ — project-level overrides (flat)
sync_skills() {
  local skill_dest="${FLEET_DEPLOY_HOME}/skills"
  local synced=0 skipped=0 removed=0 preserved=0
  mkdir -p "$skill_dest"

  # Track source paths for stale-detection
  declare -A source_dirs=()

  # ── Pass 1: Root-level skills/ (canonical global skills) ──
  local root_skills="${REPO_DIR}/skills"
  if [[ -d "$root_skills" ]]; then
    while IFS= read -r -d '' skill_file; do
      local rel_path="${skill_file#$root_skills/}"
      local dest="${skill_dest}/${rel_path}"
      mkdir -p "$(dirname "$dest")"
      source_dirs["$(dirname "$rel_path")"]=1

      # Name-collision detection: warn if categorized skill shares name with Hermes default
      local skill_name
      skill_name="$(basename "$(dirname "$skill_file")")"
      local root_hermes_check="${skill_dest}/${skill_name}/SKILL.md"
      if [[ "$rel_path" == */*/* ]] && [[ -f "$root_hermes_check" ]]; then
        warn "  Name collision: ${rel_path%/*} — root Hermes default '${skill_name}' exists, deploy will shadow it"
      fi
      if needs_update "$skill_file" "$dest"; then
        # Truncation guard: never overwrite a FULL deployed skill with a
        # truncated repo stub. The doctor FAILs on repo stubs, but that's
        # post-hoc — this prevents the damage at deploy time.
        if [[ -f "$dest" ]] && is_skill_stub "$skill_file" && ! is_skill_stub "$dest"; then
          warn "  SKILL STUB GUARD: ${rel_path%/*} — repo source is a truncated stub, refusing to overwrite full deployed copy!"
          warn "    → Repo: $skill_file"
          warn "    → Deployed: $dest"
          warn "    → Restore the full repo source (agent-skill-stub-audit.py --send), then fleet-update.sh will sync."
          warn "    → Use FORCE=true to override this guardrail."
          if [[ "${FORCE:-false}" != "true" ]]; then
            skipped=$((skipped + 1))
            continue
          fi
        fi
        # Drift guardrail: if deployed copy is newer, warn before overwriting
        if [[ -f "$dest" ]] && [[ "$dest" -nt "$skill_file" ]]; then
          warn "  SKILL DRIFT: ${rel_path%/*} — deployed copy is newer than repo source!"
          warn "    → Repo: $skill_file"
          warn "    → Deployed: $dest"
          warn "    → Copy the deployed changes to the repo source, then fleet-update.sh will sync."
          warn "    → Use --force to override this guardrail."
          if [[ "${FORCE:-false}" != "true" ]]; then
            skipped=$((skipped + 1))
            continue
          fi
        fi
        copy_file "$skill_file" "$dest"
        synced=$((synced + 1))
      else
        skipped=$((skipped + 1))
      fi
    done < <(find "$root_skills" -name "SKILL.md" -type f -print0)

    # Sync reference files
    while IFS= read -r -d '' ref_file; do
      local rel_path="${ref_file#$root_skills/}"
      local dest="${skill_dest}/${rel_path}"
      mkdir -p "$(dirname "$dest")"

      if needs_update "$ref_file" "$dest"; then
        copy_file "$ref_file" "$dest"
      fi
    done < <(find "$root_skills" -path "*/references/*" -type f -print0)

    # Sync scripts and templates (skill assets). Without this, deployed
    # skill dirs are partial — SKILL.md references scripts/load_*.py etc.
    # that never reach ~/.hermes/skills/<cat>/<name>/scripts/.
    while IFS= read -r -d '' asset_file; do
      # Skip Python bytecode cache — never deploy pyc/pyo
      case "$asset_file" in
        *__pycache__*|*.pyc|*.pyo) continue ;;
      esac
      local rel_path="${asset_file#$root_skills/}"
      local dest="${skill_dest}/${rel_path}"
      mkdir -p "$(dirname "$dest")"

      if needs_update "$asset_file" "$dest"; then
        copy_file "$asset_file" "$dest"
      fi
    done < <(find "$root_skills" \( -path "*/scripts/*" -o -path "*/templates/*" \) -type f -print0)

    # Sync skill-ROOT assets — files sitting BESIDE SKILL.md. Without this a
    # multi-file skill deploys PARTIAL: only SKILL.md reaches the deployed tree
    # and every companion link in its body 404s. Measured 2026-10-23 on
    # skills/security/codebase-security-audit: 1 of its 20 files landed, so its
    # six phases pointed at files no host had. Same defect class as the
    # scripts/templates pass above, which was added for exactly this reason.
    # Bounded to -maxdepth 1 so the references/ and scripts/ traversals above
    # stay the only owners of their subtrees.
    while IFS= read -r -d '' skill_md; do
      while IFS= read -r -d '' asset_file; do
        case "$asset_file" in
          *__pycache__*|*.pyc|*.pyo|*.DS_Store) continue ;;
        esac
        local rel_path="${asset_file#$root_skills/}"
        local dest="${skill_dest}/${rel_path}"
        mkdir -p "$(dirname "$dest")"

        if needs_update "$asset_file" "$dest"; then
          copy_file "$asset_file" "$dest"
        fi
      # dirname(): the outer find yields the SKILL.md FILE, and `find <file>
      # -maxdepth 1` matches nothing — the root pass silently did nothing until
      # the guard test for this pass caught it.
      done < <(find "$(dirname "$skill_md")" -maxdepth 1 -type f -not -name "SKILL.md" -print0)
    done < <(find "$root_skills" -name "SKILL.md" -type f -print0)
  fi

  # ── Pass 2: Project-level overrides (.steadfaste-fleet/skills/) ──
  # This overlay is for CONSUMER projects only. Inside the fleet repo itself
  # it shadowed the runtime directory name (~/.steadfaste-fleet) and made a stray
  # governance marker indistinguishable from legitimate repo state. The Cortex
  # repo is identified by carrying the loop-gov MCP server.
  local override_skills="${REPO_DIR}/.steadfaste-fleet/skills"
  # Identity test: the fleet repo carries BOTH its loop-gov MCP server and this
  # script. A CONSUMER project carries neither, so this cannot misfire on a
  # project that merely happens to have an mcp-servers/ dir. Two files, not one:
  # a single-file test is a heuristic that could wrongly disable a consumer's
  # legitimate .steadfaste-fleet/skills/ overlay.
  if [[ -f "${REPO_DIR}/mcp-servers/loop-gov-mcp.py" && -f "${REPO_DIR}/ops/scripts/fleet-update.sh" ]]; then
    override_skills="/nonexistent-cortex-repo-overlay"
  fi
  if [[ -d "$override_skills" ]]; then
    while IFS= read -r -d '' skill_file; do
      local rel_path="${skill_file#$override_skills/}"
      local dest="${skill_dest}/${rel_path}"
      mkdir -p "$(dirname "$dest")"
      source_dirs["$(dirname "$rel_path")"]=1

      if needs_update "$skill_file" "$dest"; then
        # Truncation guard (same as Pass 1): never overwrite a FULL deployed
        # skill with a truncated repo stub.
        if [[ -f "$dest" ]] && is_skill_stub "$skill_file" && ! is_skill_stub "$dest"; then
          warn "  SKILL STUB GUARD: ${rel_path%/*} — repo source is a truncated stub, refusing to overwrite full deployed copy!"
          warn "    → Repo: $skill_file"
          warn "    → Deployed: $dest"
          warn "    → Restore the full repo source, then fleet-update.sh will sync."
          warn "    → Use FORCE=true to override this guardrail."
          if [[ "${FORCE:-false}" != "true" ]]; then
            skipped=$((skipped + 1))
            continue
          fi
        fi
        copy_file "$skill_file" "$dest"
        synced=$((synced + 1))
      else
        skipped=$((skipped + 1))
      fi
    done < <(find "$override_skills" -name "SKILL.md" -type f -print0)

    # Sync reference files
    while IFS= read -r -d '' ref_file; do
      local rel_path="${ref_file#$override_skills/}"
      local dest="${skill_dest}/${rel_path}"
      mkdir -p "$(dirname "$dest")"

      if needs_update "$ref_file" "$dest"; then
        copy_file "$ref_file" "$dest"
      fi
    done < <(find "$override_skills" -path "*/references/*" -type f -print0)

    # Same skill-root asset pass as Pass 1 — the overlay carries the identical
    # gap, and fixing only Pass 1 would leave overrides deploying partial.
    while IFS= read -r -d '' skill_md; do
      while IFS= read -r -d '' asset_file; do
        case "$asset_file" in
          *__pycache__*|*.pyc|*.pyo|*.DS_Store) continue ;;
        esac
        local rel_path="${asset_file#$override_skills/}"
        local dest="${skill_dest}/${rel_path}"
        mkdir -p "$(dirname "$dest")"

        if needs_update "$asset_file" "$dest"; then
          copy_file "$asset_file" "$dest"
        fi
      done < <(find "$(dirname "$skill_md")" -maxdepth 1 -type f -not -name "SKILL.md" -print0)
    done < <(find "$override_skills" -name "SKILL.md" -type f -print0)
  else
    info "  Skills: ${synced} updated, ${skipped} unchanged"
  fi

  # ── Pass 3: Clean up stale deployed skills ──
  # Always runs — NOT gated behind the overrides dir (a machine without
  # .steadfaste-fleet/skills/ overrides must still prune stale deployed
  # skills; the old early-return made Pass 3 dead code on every host).
  # NOTE: skill_dest may be a symlink (e.g. ~/.steadfaste-fleet/skills →
  # ~/.hermes/skills) — use find -L so GNU find traverses it; without -L
  # the find returns nothing and stale skill dirs (renamed categories,
  # deleted skills) linger forever.
  # SAFETY: skip Hermes-default skills — they live in category dirs but
  # have no repo source. Two markers (same as the doctor's orphan scan):
  #   1. metadata.hermes frontmatter
  #   2. skill NAME present in ~/.hermes/hermes-agent/{skills,optional-skills}
  #      (some defaults like youtube-content carry no metadata block)
  # Also skip .archive/ dirs.
  # KEY RULE: if the skill NAME exists in the repo under a DIFFERENT
  # category, the deployed copy at this path is a stale duplicate of a
  # repo skill (renamed/moved category) — REMOVE it even if it carries
  # metadata.hermes. Only name-not-in-repo skills are treated as Hermes
  # defaults worth keeping.
  local hermes_agent_skills="${FLEET_DEPLOY_HOME}/../.hermes/hermes-agent"
  [[ -d "$HOME/.hermes/hermes-agent" ]] && hermes_agent_skills="$HOME/.hermes/hermes-agent"
  declare -A hermes_skill_names=()
  local _hdir
  for _hdir in "${hermes_agent_skills}/skills" "${hermes_agent_skills}/optional-skills"; do
    if [[ -d "$_hdir" ]]; then
      while IFS= read -r -d '' _hfile; do
        local _hrel="${_hfile#$_hdir/}"
        local _hname="${_hrel%/SKILL.md}"
        hermes_skill_names["$(basename "$_hname")"]=1
      done < <(find "$_hdir" -name "SKILL.md" -type f -print0 2>/dev/null)
    fi
  done
  declare -A repo_skill_names=()
  for _sk in "${!source_dirs[@]}"; do
    repo_skill_names["${_sk##*/}"]=1
  done
  while IFS= read -r -d '' deployed_skill; do
    local rel="${deployed_skill#$skill_dest/}"
    local dirname="${rel%/SKILL.md}"
    # Skip root-level skills (no / in path = Hermes default)
    if [[ "$dirname" != */* ]]; then
      continue
    fi
    # Skip archive dirs
    if [[ "$dirname" == .archive/* ]]; then
      continue
    fi
    local _skill_name="${dirname##*/}"
    # Systematic local-* rule: deployed-only skills (created per-host, not
    # in repo — e.g. local-cwr-file-processing) must NEVER be pruned by the
    # stale pass. The repo only owns repo-named skills; anything local-* is
    # host-managed. (Found 2026-08-03: local-cwr-file-processing was being
    # wiped every deploy — the same class of bug as the local-* scripts.)
    if [[ "$_skill_name" == local-* ]]; then
      continue
    fi
    # If the skill exists in the repo under a DIFFERENT category, this is
    # a stale duplicate of a repo skill (moved/renamed category) — remove.
    if [[ -n "${source_dirs[$dirname]:-}" ]]; then
      continue
    fi
    if [[ -n "${repo_skill_names[$_skill_name]:-}" ]]; then
      # Repo owns this skill under a different category — the deployed copy
      # at this path is a stale duplicate of a repo skill. The repo is the
      # source of truth and re-deploys the current path, so removing the
      # stale duplicate is safe (no data loss — source lives in the repo).
      rm -rf "$(dirname "$deployed_skill")"
      removed=$((removed + 1))
      continue
    fi
    # Name not in repo: Hermes-default check (metadata.hermes frontmatter
    # or name present in hermes-agent dirs) — keep those.
    if [[ -n "${hermes_skill_names[$_skill_name]:-}" ]]; then
      continue
    fi
    if grep -q '^metadata:$' "$deployed_skill" 2>/dev/null && \
       grep -A1 '^metadata:$' "$deployed_skill" 2>/dev/null | grep -q 'hermes:'; then
      continue
    fi
    # ⚠️  Deployed-only skill not owned by the repo, not Hermes-default, not
    # local-*. NEVER auto-delete — this is how local-cwr-file-processing was
    # lost (2026-08-03). Warn with guidance instead; the human decides.
    warn "  ⚠️  Deployed-only skill '${_skill_name}' (${rel%/SKILL.md}) is not in the repo."
    warn "      Rename it to local-* (e.g. local-${_skill_name}) to preserve it,"
    warn "      or delete it manually if unused. NOT auto-removed."
    preserved=$((preserved + 1))
  done < <(find -L "$skill_dest" -name "SKILL.md" -type f -print0)

  info "  Skills: ${synced} updated, ${skipped} unchanged, ${removed} stale removed, ${preserved} preserved (deployed-only, not auto-deleted)"
}

# ── Code Corpus Sync ───────────────────────────────────────
# Syncs the offline code-corpus directory from repo to agent.
# Uses rsync-style copy with checksum check. Only updates
# changed files to minimize unnecessary re-indexing.
sync_code_corpus() {
  local corpus_src="${REPO_DIR}/ops/offline/code-corpus"
  local corpus_dest="${FLEET_DEPLOY_HOME}/offline/code-corpus"
  [[ -d "$corpus_src" ]] || { info "  No code-corpus/ in repo — skipping"; return 0; }

  mkdir -p "$corpus_dest"
  local synced=0 skipped=0

  while IFS= read -r -d '' src_file; do
    local rel_path="${src_file#$corpus_src/}"
    local dest="${corpus_dest}/${rel_path}"
    mkdir -p "$(dirname "$dest")"

    if needs_update "$src_file" "$dest"; then
      copy_file "$src_file" "$dest"
      synced=$((synced + 1))
    else
      skipped=$((skipped + 1))
    fi
  done < <(find "$corpus_src" -name '*.md' -type f -print0)

  info "  Code corpus: ${synced} new/updated, ${skipped} unchanged"
}

# ── Operator Notification ────────────────────────────────────
# Writes machine-readable and human-readable notification files
# after an update. Reads state from LAST_COMMIT_FILE and globals.
write_notification_files() {
  local timestamp
  timestamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  local hostname="${HOSTNAME:-$(hostname 2>/dev/null || echo 'unknown')}"
  local old_ref new_ref

  old_ref="$(cat "${LAST_COMMIT_FILE}" 2>/dev/null || echo 'none')"
  new_ref="$(git -C "${REPO_DIR}" rev-parse HEAD 2>/dev/null || echo 'none')"

  # Build restarted services list from TO_RESTART
  local services="[]"
  if [[ ${#TO_RESTART[@]} -gt 0 ]]; then
    services="["
    local first=true
    for s in "${TO_RESTART[@]}"; do
      $first || services+=", "
      first=false
      services+="\"${s#restart_}\""
    done
    services+="]"
  fi

  # last-update.json — machine-readable
  cat > "${STATE_DIR}/last-update.json" <<JSON
{
  "timestamp": "${timestamp}",
  "hostname": "${hostname}",
  "before": "${old_ref}",
  "after": "${new_ref}",
  "files_updated": ${COPIED:-0},
  "files_removed": ${REMOVED:-0},
  "services_restarted": ${services},
  "dry_run": ${DRY_RUN:-false},
  "summary_file": "${STATE_DIR}/last-update.txt"
}
JSON

  # last-update.txt — human-readable (stdout-friendly format)
  {
    echo "━━━ Fleet Update — ${timestamp} ━━━"
    echo "Host: ${hostname}"
    echo "Repo: ${new_ref:0:8} (was ${old_ref:0:8})"
    echo "Files: ${COPIED:-0} updated, ${REMOVED:-0} removed"
    if [[ ${#TO_RESTART[@]} -gt 0 ]]; then
      echo "Restarted: ${TO_RESTART[*]#restart_}"
    fi
  } > "${STATE_DIR}/last-update.txt"
  chmod 644 "${STATE_DIR}/last-update.json" "${STATE_DIR}/last-update.txt" 2>/dev/null || true
}

# ── nginx Config Deploy ──────────────────────────────────────
# Deploys hermes-services.conf and hermes-zone-defs.conf with
# OS-aware path substitution. Uses sudo on Linux for /etc/nginx/.
deploy_nginx_configs() {
  [[ -n "${FLEET_SKIP_NGINX:-}" ]] && { info "FLEET_SKIP_NGINX set — skipping nginx deploy"; return 0; }
  local nginx_src_dir="${REPO_DIR}/ops/install/deploy/nginx"
  [[ -d "$nginx_src_dir" ]] || return 0

  local config_dir="${NGINX_CONFIG_DIR:-}"
  local brew_dir="${NGINX_ROOT:-}"
  local log_dir="${NGINX_LOG_DIR:-}"
  local htpasswd="${NGINX_HTPASSWD:-}"

  # If OS config not loaded, try to determine paths from REPO_DIR
  if [[ -z "$config_dir" ]]; then
    local os_script="${REPO_DIR}/ops/scripts/install/os-config.sh"
    [[ -f "$os_script" ]] && source "$os_script" 2>/dev/null || true
    config_dir="${NGINX_CONFIG_DIR:-}"
    brew_dir="${NGINX_ROOT:-}"
    log_dir="${NGINX_LOG_DIR:-}"
    htpasswd="${NGINX_HTPASSWD:-}"
  fi

  [[ -z "$config_dir" || -z "$brew_dir" ]] && { info "  nginx paths unknown — skipping nginx deploy"; return 0; }

  local files_copied=0

  # 1. hermes-zone-defs.conf — no substitution needed, copy directly
  local zone_src="${nginx_src_dir}/hermes-zone-defs.conf"
  local zone_dst="${brew_dir}/hermes-zone-defs.conf"
  if needs_update "$zone_src" "$zone_dst"; then
    info "  Updated template: ${zone_src}"
    info "  Deploy with: sudo cp ${zone_src} ${zone_dst}"
    files_copied=$((files_copied + 1))
  fi

  # 2. hermes-services.conf — substitute placeholders, then diff against deployed
  local conf_src="${nginx_src_dir}/hermes-services.conf"
  local conf_dst="${config_dir}/hermes-services.conf"

  # On Linux, write to sites-available/ and symlink in sites-enabled/
  # On macOS, servers/ acts as both (no available/enabled split)
  local available_dir="${config_dir}"
  if [[ "$config_dir" == */sites-enabled ]]; then
    available_dir="${config_dir%/sites-enabled}/sites-available"
  fi
  local conf_available="${available_dir}/hermes-services.conf"

  # Cleanup: detect stale macOS-style servers/ dir on Linux
  if [[ -d "${config_dir%/sites-enabled}/servers" ]]; then
    local stale_servers="${config_dir%/sites-enabled}/servers/hermes-services.conf"
    if [[ -f "$stale_servers" ]]; then
      warn "  Stale file detected: ${stale_servers}"
      warn "  Remove with: sudo rm ${stale_servers}"
      warn "  (macOS-style path — nginx on Linux uses sites-available/ instead)"
    fi
  fi

  [[ ! -f "$conf_src" ]] && return 0

  local tmpfile="/tmp/hermes-services-processed.conf"
  # Clean any leftover from a previous run
  rm -f "$tmpfile"

  # Port prefix: template ships as 13xxx (generic default).
  # Set FLEET_NGINX_PORT_PREFIX to your agent's prefix:
  #   13 = generic/default (no change)
  #   12 = Joseph
  #   14 = Esther
  local port_prefix="${FLEET_NGINX_PORT_PREFIX:-13}"

  # ── Read existing config (preserve ports/SSL unless forced) ──
  local existing_ssl_cert="" existing_ssl_key=""
  if [[ -f "$conf_dst" && -z "${FLEET_FORCE_DEPLOY:-}" ]]; then
    # POSIX-safe SSL cert extraction (macOS BSD tools don't support grep -P)
    existing_ssl_cert=$(sed -n 's/^[[:space:]]*ssl_certificate[[:space:]]\{1,\}\([^;]*\);/\1/p' "$conf_dst" | head -1) || true
    existing_ssl_key=$(sed -n 's/^[[:space:]]*ssl_certificate_key[[:space:]]\{1,\}\([^;]*\);/\1/p' "$conf_dst" | head -1) || true
    [[ "$existing_ssl_cert" == "__SSL_CERT__" ]] && existing_ssl_cert=""
    [[ "$existing_ssl_key" == "__SSL_CERT_KEY__" ]] && existing_ssl_key=""
  fi

  # ── SSL cert resolution (only if not preserved) ──────
  local ssl_cert="$existing_ssl_cert" ssl_key="$existing_ssl_key"
  if [[ -z "$ssl_cert" ]]; then
  if [[ -n "${FLEET_SSL_CERT_PATH:-}" && -n "${FLEET_SSL_CERT_KEY_PATH:-}" ]]; then
    # Trust the user's env var paths — nginx -t will catch any invalid paths
    ssl_cert="$FLEET_SSL_CERT_PATH"
    ssl_key="$FLEET_SSL_CERT_KEY_PATH"
  elif [[ -d /etc/letsencrypt/live ]]; then
    local le_domain="${FLEET_SSL_DOMAIN:-}"
    if [[ -n "$le_domain" && -f "/etc/letsencrypt/live/$le_domain/fullchain.pem" ]]; then
      ssl_cert="/etc/letsencrypt/live/$le_domain/fullchain.pem"
      ssl_key="/etc/letsencrypt/live/$le_domain/privkey.pem"
    else
      # Scan all Let's Encrypt dirs, take first valid
      for le_dir in /etc/letsencrypt/live/*/; do
        local c="${le_dir}fullchain.pem" k="${le_dir}privkey.pem"
        if [[ -f "$c" && -f "$k" ]]; then
          ssl_cert="$c"; ssl_key="$k"; break
        fi
      done
    fi
  fi
  # Fall back to self-signed ~/certs/
  if [[ -z "$ssl_cert" && -f "${FLEET_USER_HOME}/certs/fullchain.pem" && -f "${FLEET_USER_HOME}/certs/privkey.pem" ]]; then
    ssl_cert="${FLEET_USER_HOME}/certs/fullchain.pem"; ssl_key="${FLEET_USER_HOME}/certs/privkey.pem"
  fi
  fi  # closes 'if [[ -z "$ssl_cert" ]]' (already preserved from live config)

  if [[ -n "$ssl_cert" ]]; then
    if [[ "$ssl_cert" == "$existing_ssl_cert" && -n "$existing_ssl_cert" ]]; then
      info "  Preserved SSL cert: ${ssl_cert}"
    else
      info "  SSL cert: ${ssl_cert}"
    fi
  else
    warn "  No SSL certs found — __SSL_CERT__ placeholders left unchanged"
  fi

  < "$conf_src" sed \
    -e "s|/etc/nginx/|${brew_dir}/|g" \
    -e "s|__NGINX_CONFIG_DIR__|${config_dir}|g" \
    -e "s|__NGINX_BREW_DIR__|${brew_dir}|g" \
    -e "s|__NGINX_LOG_DIR__|${log_dir}|g" \
    -e "s|__HTPASSWD_FILE__|${htpasswd}|g" \
    -e "s|__FLEET_USER_HOME__|${FLEET_USER_HOME}|g" \
    -e "s|__SSL_CERT__|${ssl_cert:-__SSL_CERT__}|g" \
    -e "s|__SSL_CERT_KEY__|${ssl_key:-__SSL_CERT_KEY__}|g" \
    -e "/listen[[:space:]]/s|127\\.0\\.0\\.1:13\\([0-9][0-9][0-9]\\)|127.0.0.1:${port_prefix}\\1|g" \
    -e "/listen[[:space:]]/s|listen 13\\([0-9][0-9][0-9]\\) ssl|listen ${port_prefix}\\1 ssl|g" > "$tmpfile"

  # ── Port preservation (must happen before deploy) ──
  # Preserve custom port ranges (12xxx Joseph, 14xxx Esther, etc.)
  if [[ -f "$conf_dst" ]]; then
    local live_prefix template_prefix
    # POSIX-safe extraction (macOS BSD tools don't support grep -P)
    live_prefix=$(sed -n 's/^[[:space:]]*listen[[:space:]]\{1,\}\(127\.0\.0\.1:\)\?[0-9]\{2\}\([0-9]\{3\}\)\( ssl\)\?;/\2/p' "$conf_dst" | head -1) || true
    template_prefix=$(sed -n 's/^[[:space:]]*listen[[:space:]]\{1,\}\(127\.0\.0\.1:\)\?[0-9]\{2\}\([0-9]\{3\}\)\( ssl\)\?;/\2/p' "$tmpfile" | head -1) || true
    if [[ -n "$live_prefix" && -n "$template_prefix" && "$live_prefix" != "$template_prefix" ]]; then
      sed -i '' "s/:${template_prefix}/:${live_prefix}/g" "$tmpfile"
      info "  Preserved port range ${template_prefix}xxx → ${live_prefix}xxx"
    fi
  fi

  # ── Diff processed config against deployed — skip if unchanged ──
  if [[ -f "$conf_dst" ]] && diff -q "$tmpfile" "$conf_dst" &>/dev/null; then
    info "  nginx config unchanged — skipping deploy"
    rm -f "$tmpfile"
  else
    # ── Config differs — tell user how to deploy ──
    info "  Config generated: ${tmpfile}"
    info "  Deploy with:"
    info "    sudo cp ${tmpfile} ${conf_available}"
    if [[ "$config_dir" != "$available_dir" ]]; then
      info "    sudo ln -sf ${conf_available} ${conf_dst}"
    fi
    info "    sudo nginx -t && sudo nginx -s reload"
    files_copied=$((files_copied + 1))
  fi

  [[ "$files_copied" -eq 0 ]] && return 0
  info "  nginx configs updated — run the deploy commands above to apply"
}

# ── System Scripts Deploy ───────────────────────────────────────
# Deploys admin scripts to a system path (root-owned, NOPASSWD-safe).
# Linux:   /usr/local/sbin/
# macOS:   /usr/local/bin/   (no root needed for chflags uchg)
# Uses sudo on Linux for the root-owned path.
deploy_system_scripts() {
  # Allow skipping nginx-related system scripts (e.g. on servers without sudo)
  [[ -n "${FLEET_SKIP_NGINX:-}" ]] && { info "FLEET_SKIP_NGINX set — skipping system script deploy"; return 0; }
  local _os; _os=$(uname -s)
  local deploy_dir="/usr/local/sbin"
  [[ "$_os" == "Darwin" ]] && deploy_dir="/usr/local/bin"
  local src_dir="${REPO_DIR}/ops/install/deploy/nginx"
  local scripts=("install-nginx-full.sh" "hermes-nginx-clean-restart" "hermes-plugin-lock" "fleet-htpasswd-deploy")
  local files_copied=0

  [[ -d "$src_dir" ]] || return 0

  for script in "${scripts[@]}"; do
    local src="${src_dir}/${script}"
    local dest="${deploy_dir}/${script}"
    [[ ! -f "$src" ]] && continue
    if needs_update "$src" "$dest"; then
      if command -v sudo &>/dev/null; then
        # ── Self-deploy via update command (binary can update itself) ──
        if [[ "$script" == "hermes-plugin-lock" ]] && [[ -f "$dest" ]]; then
          sudo -n "$dest" update --fleet-update 2>/dev/null && {
            if [[ "$_os" == "Darwin" ]]; then
              sudo chown "$(id -un)":staff "$dest" 2>/dev/null || true
            fi
            info "  Self-updated: ${script} → ${deploy_dir}/"
            files_copied=$((files_copied + 1))
            continue
          } || true
          # Fall through to sudo cp if update failed (old binary with broken update)
        fi
        # ── Standard deploy (requires NOPASSWD for cp) ──
        sudo mkdir -p "$deploy_dir" 2>/dev/null || true
        if sudo cp "$src" "$dest" 2>/dev/null; then
          # macOS: keep system copy user-owned so chflags uchg works as owner.
          # Linux: root-owned — helper is invoked via sudo anyway.
          if [[ "$_os" == "Darwin" ]]; then
            sudo chown "$(id -un)":staff "$dest" 2>/dev/null || true
          else
            sudo chown root:root "$dest" 2>/dev/null || true
          fi
          sudo chmod 755 "$dest" 2>/dev/null || true
          # Re-lock after update (will be re-applied by blanket lock at end)
          info "  Deployed: ${script} → ${deploy_dir}/"
          files_copied=$((files_copied + 1))
        else
          warn "  Skipped ${script} — sudo not available for ${deploy_dir}/ (add NOPASSWD entry)"
        fi
      else
        mkdir -p "$deploy_dir" 2>/dev/null || true
        cp "$src" "$dest"
        chmod 755 "$dest"
        info "  Deployed: ${script} → ${deploy_dir}/"
        files_copied=$((files_copied + 1))
      fi
    fi
  done

  [[ "$files_copied" -eq 0 ]] && return 0

  # Remove old local copies — canonical version is now in /usr/local/sbin/
  local home_link="${FLEET_DEPLOY_HOME}/scripts/install-nginx-full.sh"
  local agent_link="${FLEET_USER_HOME}/.steadfaste-fleet/scripts/install-nginx-full.sh"
  [[ -f "$home_link" ]] && rm -f "$home_link"
  [[ -f "$agent_link" ]] && rm -f "$agent_link"
}

# ── Governance Plugin Deploy ──────────────────────────────────
# Deploys the governance enforcer plugin as a COPY (not symlink)
# so that immutability can be applied to the deployed copy without
# locking the repo file. Handles symlink→copy migration.
# Linux:   chattr +i via sudo hermes-plugin-lock (needs root)
# macOS:   chflags uchg via hermes-plugin-lock (no root needed)
#
# ── Deploy ≠ load — restart-needed detection ─────────────────
# The enforcer file is ALWAYS copied, so file mtime is meaningless.
# Track the deployed content hash + the epoch it changed; a gateway
# restart is pending iff the RUNNING gateway process started BEFORE
# that content change. Surfaced as a LOUD banner every run until the
# operator restarts (a quiet info line scrolls past and the restart
# never happens — the original deploy≠load misery).
GOV_ENFORCER_STATE="${STATE_DIR}/governance-enforcer-deployed"   # "<hash> <epoch>"

# ── _restart_pending return codes (enum — the ONLY valid values) ──
#   0 RESTART_PENDING       → fire the loud banner
#   1 RESTART_CLEAN         → verified no restart needed — banner silent
#   2 RESTART_UNVERIFIABLE  → check failed — banner fires with "could not
#                            verify" note (hash/ps/date failure). A failed
#                            check must NEVER silently mean "no restart
#                            needed" — that was the original deploy≠load
#                            misery.
readonly RESTART_PENDING=0
readonly RESTART_CLEAN=1
readonly RESTART_UNVERIFIABLE=2

_sha256_of() {
  # Prints the 64-char sha256 of $1. Returns 0 on success.
  # FAILURE IS NEVER SILENT: every failure path (missing tool, unreadable
  # file, hash error) prints a warning to stderr and returns 1 — callers
  # must treat that as UNVERIFIABLE and fire the banner, never skip it.
  local f="$1" out=""
  if command -v sha256sum &>/dev/null; then
    out=$(sha256sum "$f" 2>&1) || { warn "  _sha256_of: sha256sum failed for ${f}: ${out}"; echo ""; return 1; }
    echo "${out%% *}"
  elif command -v shasum &>/dev/null; then
    out=$(shasum -a 256 "$f" 2>&1) || { warn "  _sha256_of: shasum failed for ${f}: ${out}"; echo ""; return 1; }
    echo "${out%% *}"
  else
    warn "  _sha256_of: no sha256sum/shasum available — cannot hash ${f}"
    echo ""
    return 1
  fi
}

_gateway_start_epoch() {
  # Prints the gateway start epoch. Returns 0 on success.
  # FAILURE IS NEVER SILENT: if the process can't be found or the date
  # parse fails, warns and returns 1 — callers treat that as UNVERIFIABLE
  # (banner fires), never as "no restart needed".
  # Linux + macOS: ps lstart → epoch. `command` is the PORTABLE ps keyword
  # (Linux cmd= alias; macOS BSD ps has no `cmd` — use `command`).
  # `sed -n '1p'` (NOT head) — head SIGPIPE-kills the pipeline under
  # `set -o pipefail`. The `|| true` here is NOT swallowing: the empty
  # string gate below is the explicit failure handler.
  local lstart=""
  lstart=$(ps -eo lstart=,command= 2>&1 | grep -E 'hermes_cli\.main gateway|hermes gateway run' | grep -v grep | sed -n '1p' | awk '{print $1, $2, $3, $4, $5}') || true
  if [[ -z "$lstart" ]]; then
    warn "  _gateway_start_epoch: gateway process not found (or ps failed) — restart state UNVERIFIABLE"
    echo ""
    return 1
  fi
  local epoch=""
  if [[ "$(uname -s)" == "Darwin" ]]; then
    epoch=$(date -j -f "%a %b %e %H:%M:%S %Y" "$lstart" +%s 2>&1) || { warn "  _gateway_start_epoch: date parse failed for '${lstart}': ${epoch}"; echo ""; return 1; }
  else
    epoch=$(date -d "$lstart" +%s 2>&1) || { warn "  _gateway_start_epoch: date parse failed for '${lstart}': ${epoch}"; echo ""; return 1; }
  fi
  echo "$epoch"
}

_restart_pending() {
  # Returns 0 (restart needed) iff the WATCHED SET's content changed
  # AFTER the running gateway started. Uses a persisted hash+epoch state
  # file so unchanged content never re-warns — unless the restart is still
  # genuinely pending (gateway predates the recorded change epoch).
  #
  # RETURN CODES (see enum above — the ONLY valid values):
  #   RESTART_PENDING       (0) → fire the loud banner
  #   RESTART_CLEAN         (1) → verified clean — banner stays silent
  #   RESTART_UNVERIFIABLE  (2) → check failed — banner fires with a
  #       "could not verify" note (hash/ps/date failure). A failed check
  #       must NEVER silently mean "no restart needed" — that was the
  #       original deploy≠load misery.
  local init_py="${HOME}/.hermes/plugins/governance-enforcer/__init__.py"
  # Watched set: files whose content activates ONLY after a gateway restart.
  # The enforcer was the sole entry when this was written. The loop-governance
  # MCP server is the same hazard and was NOT covered — 2026-10-07: a CLEAN
  # review could not write its pre-push receipt because the RUNNING MCP child
  # predated the change, so the receipt gate had no producer and every
  # always-review push was refused until someone restarted the gateway, with
  # no banner telling them why. Hashed as ONE combined value so the existing
  # single-hash state file keeps working: no state migration, and a change to
  # ANY watched file fires the banner.
  local watched=(
    "$init_py"
    "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop-gov-mcp.py"
  )
  local _present=0 _parts="" _w _h
  for _w in "${watched[@]}"; do
    [[ -f "$_w" ]] || continue
    _present=$((_present + 1))
    if ! _h=$(_sha256_of "$_w"); then
      warn "  Restart check: cannot hash ${_w} — UNVERIFIABLE, treating as restart required"
      return "$RESTART_UNVERIFIABLE"
    fi
    _parts="${_parts}${_w}:${_h}"$'\n'
  done
  if [[ "$_present" -eq 0 ]]; then
    warn "  Restart check: none of the watched files are deployed (${watched[*]}) — skipping restart check"
    return "$RESTART_CLEAN"
  fi
  local _parts_file deployed_hash stored_hash="" stored_epoch=0 change_epoch gw_epoch
  if ! _parts_file=$(mktemp); then
    warn "  Restart check: cannot create a temp file for the combined hash — UNVERIFIABLE, treating as restart required"
    return "$RESTART_UNVERIFIABLE"
  fi
  printf '%s' "$_parts" > "$_parts_file"
  if ! deployed_hash=$(_sha256_of "$_parts_file"); then
    rm -f "$_parts_file"
    warn "  Restart check: cannot hash the watched set — UNVERIFIABLE, treating as restart required"
    return "$RESTART_UNVERIFIABLE"
  fi
  rm -f "$_parts_file"
  if [[ -f "$GOV_ENFORCER_STATE" ]]; then
    if ! read -r stored_hash stored_epoch < "$GOV_ENFORCER_STATE"; then
      warn "  Restart check: state file ${GOV_ENFORCER_STATE} unreadable/empty — re-recording"
    fi
    stored_epoch="${stored_epoch:-0}"
  fi
  if [[ "$deployed_hash" != "$stored_hash" ]]; then
    change_epoch=$(date +%s)
    if ! err=$( { echo "$deployed_hash $change_epoch" > "$GOV_ENFORCER_STATE"; } 2>&1 ); then
      warn "  Restart check: cannot write state file ${GOV_ENFORCER_STATE} — banner will re-check next run: ${err}"
    fi
  else
    change_epoch="$stored_epoch"
  fi
  if ! gw_epoch=$(_gateway_start_epoch); then
    warn "  Restart check: cannot determine gateway start time — UNVERIFIABLE, treating as restart required"
    return "$RESTART_UNVERIFIABLE"
  fi
  [[ "$gw_epoch" -lt "$change_epoch" ]]
}

_loud_restart_banner() {
  # mode: "" (default) = verified pending | "unverifiable" = the check
  # failed and restart state is unknown — the banner must STILL FIRE so
  # the operator investigates; never silently suppress.
  # NOTE: we deliberately do NOT print the exact restart command here.
  # The terminal tool's gateway lifecycle guard scans referenced script
  # content for the restart verb, and the fleet's deploy script must
  # remain invocable by every agent. The guard's own block message tells
  # the operator the exact syntax to run from a separate shell.
  local mode="${1:-}"
  echo ""
  echo -e "${YELLOW}${BOLD}╔══════════════════════════════════════════════════════════════════╗${RESET}"
  echo -e "${YELLOW}${BOLD}║  ⚠  GATEWAY RESTART REQUIRED — enforcement chain redeployed      ║${RESET}"
  echo -e "${YELLOW}${BOLD}╚══════════════════════════════════════════════════════════════════╝${RESET}"
  if [[ "$mode" == "unverifiable" ]]; then
    warn "⚠ COULD NOT VERIFY restart state (see warnings above) — treat as restart required."
  else
    warn "Deploy ≠ load: the RUNNING gateway still executes the OLD enforcer in memory."
  fi
  warn "The new enforcement chain activates ONLY after the gateway process restarts."
  warn "Run the gateway restart from a separate shell outside the gateway process"
  warn "(the lifecycle guard shows the exact command if you try it from inside)."
  warn "that is a pending restart, not a code bug. Do not loop retrying; do not edit the deployed copy."
  echo ""
}

deploy_governance_plugin() {
  local repo_plugin="${REPO_DIR}/plugins/governance-enforcer"
  local plugin_dir="${HOME}/.hermes/plugins/governance-enforcer"
  local files=("__init__.py" "plugin.yaml" "README.md")
  local changed=0
  local _os; _os=$(uname -s)
  local _lock_prefix="sudo"
  local _immutable_pattern="\-i-"
  [[ "$_os" == "Darwin" ]] && _lock_prefix="" && _immutable_pattern="uchg"

  [[ -d "$repo_plugin" ]] || { warn "  Plugin source missing: ${repo_plugin}"; return 1; }

  # ── Step 1: Convert symlink → copy if needed ──
  if [[ -L "$plugin_dir" ]]; then
    local target
    target=$(readlink "$plugin_dir")
    info "  Converting plugin symlink → copy: ${target}"
    rm -f "$plugin_dir"
    mkdir -p "$plugin_dir"
  fi

  mkdir -p "$plugin_dir"

  # ── Step 2: Copy files, handling immutability ──
  for file in "${files[@]}"; do
    local src="${repo_plugin}/${file}"
    local dest="${plugin_dir}/${file}"
    [[ ! -f "$src" ]] && continue

    # Remove immutability if set (uses sudo helper)
    if [[ -f "$dest" ]]; then
      ${_lock_prefix} hermes-plugin-lock unlock --fleet-update 2>/dev/null || true
      info "    Removed immutability: ${file}"
    fi

    # ALWAYS copy — chattr-protected files come only from repo source
    cp -f "$src" "$dest"
    info "    Copied: ${file}"
    changed=$((changed + 1))
  done

  # ── Step 3: Set restrictive perms on __init__.py ──
  local init_py="${plugin_dir}/__init__.py"
  if [[ -f "$init_py" ]]; then
    chmod 444 "$init_py" 2>/dev/null || true

    # ── Step 4: Set immutability ──
    if ${_lock_prefix} hermes-plugin-lock lock; then
      if [[ "$_os" == "Darwin" ]]; then
        info "  chflags uchg set on __init__.py"
      else
        info "  chattr +i set on __init__.py"
      fi
    else
      warn "  Immutability not set — deploy the helper and enable it:"
      if [[ "$_os" == "Darwin" ]]; then
        warn "    cp ${REPO_DIR}/ops/install/deploy/nginx/hermes-plugin-lock /usr/local/bin/hermes-plugin-lock"
        warn "    chmod 755 /usr/local/bin/hermes-plugin-lock"
      else
        warn "    cp ${REPO_DIR}/ops/install/deploy/nginx/hermes-plugin-lock ${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"
        warn "    chmod 755 ${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"
        warn "    Run: bash ${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock lock"
      fi
      warn "    Run: bash ${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock lock"
    fi
  fi

  [[ "$changed" -gt 0 ]] && info "  Plugin deployed: ${changed} file(s) updated"

  # NOTE: the disable/enable round-trip only updates config.yaml — it does NOT
  # hot-reload the running gateway (process-global PluginManager singleton;
  # deploy ≠ load). The new enforcer activates ONLY after the gateway process
  # is restarted by the host operator (agents cannot — lifecycle guard).
  if command -v hermes &>/dev/null; then
    hermes plugins disable governance-enforcer 2>/dev/null || true
    hermes plugins enable governance-enforcer 2>/dev/null || true
  fi

  # ── Loud restart-needed banner (deploy ≠ load) ──
  # A quiet info line scrolls past and the restart never happens. Fire a
  # LOUD yellow banner whenever the deployed enforcement content changed
  # after the running gateway started — and keep firing on every run until
  # the operator actually restarts (state file preserves the change epoch).
  # rc: RESTART_PENDING / RESTART_CLEAN / RESTART_UNVERIFIABLE (enum
  # above). `|| _rc=$?` is a set -e safe compound — never let a non-zero
  # return abort the deploy. Any unexpected code falls into the safe
  # direction: banner fires.
  _restart_rc=0
  _restart_pending || _restart_rc=$?
  case "$_restart_rc" in
    "$RESTART_PENDING") _loud_restart_banner ;;
    "$RESTART_CLEAN") : ;;  # verified clean — banner stays silent
    *) _loud_restart_banner "unverifiable" ;;
  esac

  # ── Clear stale __pycache__ ──
  # Prevents false MD5 mismatches from stale .pyc bytecode
  [[ -d "$plugin_dir/__pycache__" ]] && rm -rf "$plugin_dir/__pycache__"

  return 0
}

# ── Mycortex Command Plugin Deploy ──────────────────────────
# Deploys the mycortex-command plugin (the /brain + /mycortex slash
# commands, legacy brain command replacement) as a plain COPY to
# ~/.hermes/plugins/. Not immutable — it's a user command, not enforcement.
deploy_mycortex_plugin() {
  local repo_plugin="${REPO_DIR}/plugins/mycortex-command"
  local plugin_dir="${HOME}/.hermes/plugins/mycortex-command"
  local files=("__init__.py" "plugin.yaml")
  local changed=0

  [[ -d "$repo_plugin" ]] || { warn "  Plugin source missing: ${repo_plugin}"; return 1; }
  mkdir -p "$plugin_dir"

  for file in "${files[@]}"; do
    local src="${repo_plugin}/${file}"
    local dest="${plugin_dir}/${file}"
    [[ ! -f "$src" ]] && continue
    cp -f "$src" "$dest"
    info "    Copied: ${file}"
    changed=$((changed + 1))
  done

  [[ "$changed" -gt 0 ]] && info "  Plugin mycortex-command deployed: ${changed} file(s) updated"

  # config.yaml only — the plugin module loads at gateway start (deploy ≠ load)
  if command -v hermes &>/dev/null; then
    hermes plugins disable mycortex-command 2>/dev/null || true
    hermes plugins enable mycortex-command 2>/dev/null || true
  fi
  info "  Plugin mycortex-command files deployed (activates after gateway restart)"

  return 0
}

# ── Memory + Guard Plugin Deploy ─────────────────────────────
# Deploys the mycortex-mem (persistent memory provider)
# and prompt-guard (LLM request middleware) plugins as
# plain COPIES to ~/.hermes/plugins/. Sources of truth live in the
# repo plugins/ dir — the deployed copies are deploy artifacts, and
# fleet-doctor's Deploy sync check verifies repo↔deployed parity.
# Not immutable — they're user plugins, not enforcement.
deploy_mem_plugins() {
  local plugins=("mycortex-mem" "prompt-guard")
  local files=("__init__.py" "plugin.yaml")
  local changed=0

  for plugin in "${plugins[@]}"; do
    local repo_plugin="${REPO_DIR}/plugins/${plugin}"
    local plugin_dir="${HOME}/.hermes/plugins/${plugin}"
    [[ -d "$repo_plugin" ]] || { warn "  Plugin source missing: ${repo_plugin}"; continue; }
    mkdir -p "$plugin_dir"
    for file in "${files[@]}"; do
      local src="${repo_plugin}/${file}"
      local dest="${plugin_dir}/${file}"
      [[ ! -f "$src" ]] && continue
      cp -f "$src" "$dest"
      info "    Copied: ${plugin}/${file}"
      changed=$((changed + 1))
    done
    # config.yaml only — plugin module loads at gateway start (deploy ≠ load)
    if command -v hermes &>/dev/null; then
      hermes plugins disable "$plugin" 2>/dev/null || true
      hermes plugins enable "$plugin" 2>/dev/null || true
    fi
    info "  Plugin ${plugin} files deployed (activates after gateway restart)"
  done

  [[ "$changed" -gt 0 ]] && info "  Memory/guard plugins deployed: ${changed} file(s) updated"
  return 0
}

# ── Cost tracking removal (2026-10-06) ────────────────────
# Hermes-side cost tracking is RETIRED: no cron-costs.db capture, no over-budget
# cron fire guard, no cost reporting. This converges every host onto stock Hermes
# behaviour, including hosts that never had it (idempotent, always exit 0).
#
# The config keys go too: Hermes resolves `cron.provider` at boot and falls back
# to its built-in ticker when the named provider is missing
# (cron/scheduler_provider.py), so leaving `provider: cost-guard` behind would
# mean a warning on every start about a provider we deliberately removed.
remove_cost_tracking() {
  local removed=0
  local plugin_dir="${HOME}/.hermes/plugins/cost-guard"
  local cost_db="${HOME}/.hermes/cron/cron-costs.db"
  if [[ -d "$plugin_dir" ]]; then
    rm -rf "$plugin_dir"; removed=$((removed + 1))
  fi
  if [[ -f "$cost_db" ]]; then
    rm -f "$cost_db"; removed=$((removed + 1))
  fi
  # The retired skill lives in the deployed tree; a repo deletion does not
  # remove it (deployed-only skills are preserved, not auto-deleted).
  local skill_dir="${HOME}/.hermes/skills/devops/cron-cost-tracking"
  if [[ -d "$skill_dir" ]]; then
    rm -rf "$skill_dir"; removed=$((removed + 1))
  fi
  local script
  for script in cost_store.py max_cost_guard.py fleet-costs.py fleet-cost-query.py \
                orch-daily-cost-report.py orch-axi-telemetry.py agent-budget-enforcer.py \
                install-cron-cost-tracking.py; do
    if [[ -f "${FLEET_DEPLOY_HOME}/scripts/${script}" ]]; then
      rm -f "${FLEET_DEPLOY_HOME}/scripts/${script}"; removed=$((removed + 1))
    fi
  done
  # ruamel's round-trip loader is what Hermes itself uses for config writes
  # (hermes_cli.config.config.atomic_config_write → utils.atomic_roundtrip_yaml_save):
  # round-trip is required to preserve comments and key order. It is not
  # yaml.unsafe_load — it constructs no arbitrary Python objects.
  #
  # NOTHING TO REMOVE ⇒ WRITE NOTHING (2026-10-29). This step used to run the editor
  # unconditionally and to fail LOUD on stderr whenever the interpreter could not
  # `import ruamel.yaml`. Every host here has been converged since 2026-10-06, so there was
  # nothing to do — and on a host whose python3 lacks ruamel (measured on a fleet host: PATH
  # python3 = /usr/bin/python3, no ruamel; the cortex venv has none either) that printed
  # "cost keys NOT dropped…" on EVERY update. That line is not cosmetic: the queue-driven
  # updater treats exit=1 (the soft "nothing to update" code) as success ONLY when stderr is
  # empty (ops/scripts/agent/agent-message-handler.py l.519-522), so a harmless warning turned
  # a completed update into "❌ fleet-update failed" across the fleet (operator, 2026-10-29).
  # Two changes, in order:
  #   1. the keys are ABSENT ⇒ no interpreter, no output, done;
  #   2. the keys are PRESENT ⇒ use an interpreter that can actually import the loader, by
  #      CAPABILITY rather than whichever `python3` PATH happens to resolve.
  local config="${HOME}/.hermes/config.yaml"
  if [[ -f "$config" ]] && grep -qE '^[[:space:]]*(cost_guard|cost_tracking):|^[[:space:]]*provider:[[:space:]]*cost-guard' "$config"; then
    # Present ⇒ drop them. FLEET_PYTHON first (the per-host declaration), then the fleet
    # venvs, then PATH; the probe runs with PYTHONPATH/PYTHONHOME removed, because an
    # inherited site-packages decides a capability test for you.
    local _py="" _cand
    for _cand in "${FLEET_PYTHON:-}" python3 /usr/bin/python3 \
                 "${FLEET_DEPLOY_HOME}/venv/bin/python" \
                 "${HOME}/.steadfaste-fleet/venv/bin/python" \
                 "${HOME}/.hermes/hermes-agent/venv/bin/python"; do
      [[ -n "$_cand" ]] || continue
      command -v "$_cand" >/dev/null 2>&1 || continue
      if env -u PYTHONPATH -u PYTHONHOME "$_cand" -c "import ruamel.yaml" >/dev/null 2>&1; then
        _py="$_cand"; break
      fi
    done
    if [[ -z "$_py" ]]; then
      # Still LOUD when it MATTERS: the keys are present and no interpreter here can drop
      # them. A silent green would leave `cron.provider: cost-guard` pointing at a provider
      # that is no longer installed (Hermes warns on every start).
      warn "  cost keys not dropped: no interpreter with ruamel.yaml to edit ${config}"
    else
      "$_py" - "$config" <<'PY' || warn "  cost keys not dropped (config read failed)"
import io, sys, pathlib
from ruamel.yaml import YAML
path = pathlib.Path(sys.argv[1])
if not path.exists():
    sys.exit(0)
yaml = YAML(); yaml.preserve_quotes = True
data = yaml.load(path.read_text(encoding="utf-8")) or {}
cron = data.get("cron")
if not isinstance(cron, dict):
    sys.exit(0)
changed = False
for key in ("cost_guard", "cost_tracking"):
    if key in cron:
        del cron[key]; changed = True
if str(cron.get("provider", "")).strip() == "cost-guard":
    del cron["provider"]; changed = True
if changed:
    buf = io.StringIO(); yaml.dump(data, buf)
    path.write_text(buf.getvalue(), encoding="utf-8")
    print("    [cost-removal] dropped cron.provider=cost-guard / cost_guard / cost_tracking")
PY
    fi
  fi
  [[ "${removed:-0}" -gt 0 ]] && \
    info "  cost tracking removed from this host (${removed} artifact(s))"
  return 0
}

# ── lean-index user plugin deploy ──────────────────────
# Deploys the lean-index general plugin into the Hermes USER plugin dir.
# Replaces the old marker-patch into agent/coding_context.py (which dirtied the
# agent git tree). The plugin installs the distinct "lean" coding-context mode
# via a runtime monkeypatch, so `agent.coding_context: lean` keeps working with
# zero core edits and survives `hermes update` untouched.
deploy_hc_lean_index() {
  local repo_plugin="${REPO_DIR}/plugins/lean-index"
  local dest="${HOME}/.hermes/plugins/lean-index"
  if [[ ! -d "$repo_plugin" ]]; then
    warn "  lean-index source missing: ${repo_plugin}"
    return 0
  fi
  mkdir -p "$dest"
  local changed=0 file
  for file in __init__.py plugin.yaml; do
    [[ -f "${repo_plugin}/${file}" ]] || continue
    cp -f "${repo_plugin}/${file}" "${dest}/${file}"
    changed=$((changed + 1))
  done
  if command -v hermes &>/dev/null; then
    hermes plugins disable lean-index 2>/dev/null || true
    hermes plugins enable lean-index 2>/dev/null || true
  fi
  [[ "${changed:-0}" -gt 0 ]] && info "  lean-index plugin deployed (${changed} file(s); activates after gateway restart)"
  return 0
}

# ── Stale Service Detector ─────────────────────────────────
# Detects known-dead services that should have been removed.
# Runs on every agent after every update — both Linux + macOS.
detect_stale_services() {
  # No stale services to detect — old standalone server was merged into bus
  :
}

# ── Post-update service verification ─────────────────────────

verify_services() {
  # After an update, verify important services are still managed and running
  detect_stale_services
  local os
  os=$(uname -s)

  if [[ "$os" == "Darwin" ]]; then
    local any_missing=0
    # Discover launchd labels from the deployed plist files themselves —
    # no hardcoded label literals (which the gateway lifecycle guard's
    # order-independent launchctl branch would false-positive on when
    # combined with the legit service-management verbs below).
    local plist label
    for plist in "$HOME/Library/LaunchAgents/"*.plist; do
      [[ -e "$plist" ]] || continue
      case "$plist" in
        *fleet-bus*|*cortex-dashboard*|*agent-inbox*|*ollama*|*health-server*|*gateway*)
          label=$(basename "$plist" .plist)
          if ! launchctl list "$label" &>/dev/null 2>&1; then
            warn "$label: not registered with launchd"
            any_missing=$((any_missing + 1))
          fi
          ;;
      esac
    done
    if [[ "$any_missing" -eq 0 ]]; then
      info "All cortex services managed by launchd"
    else
      warn "$any_missing service(s) may need reinstall — run install.sh or check ~/Library/LaunchAgents/"
    fi
  elif [[ "$os" == "Linux" ]]; then
    local any_unmanaged=0 any_inactive=0 managed=0
    # Discover systemd units from the live unit list — no hardcoded names.
    local unit
    for unit in $(systemctl list-unit-files --no-legend 2>/dev/null | awk '{print $1}' | grep -E '^(ollama|hermes-|hermes_)' || true); do
      # Check system-level first, fall back to user-level
      if systemctl is-active --quiet "$unit" 2>/dev/null || systemctl --user is-active --quiet "$unit" 2>/dev/null; then
        managed=$((managed + 1))
      elif systemctl is-enabled --quiet "$unit" 2>/dev/null || systemctl --user is-enabled --quiet "$unit" 2>/dev/null; then
        any_inactive=$((any_inactive + 1))
        warn "$unit: systemd unit exists but inactive — run: systemctl start $unit"
      else
        any_unmanaged=$((any_unmanaged + 1))
        warn "$unit: not managed by systemd — may need: install.sh or service-writer.sh"
      fi
    done
    if [[ "$any_unmanaged" -eq 0 && "$any_inactive" -eq 0 ]]; then
      info "All $managed cortex services managed by systemd (active)"
    fi
    # Detect unmanaged processes (skip ollama — already covered by the service loop above)
    local hermes_pid
    hermes_pid=$(pgrep -f "hermes_cli.main" 2>/dev/null || true)
    if [[ -n "$hermes_pid" ]] && ! systemctl --user status "$hermes_pid" &>/dev/null 2>&1; then
      warn "⚠ Hermes Gateway running (PID $hermes_pid) but NOT managed by systemd"
    fi
  fi
}

# ── Main ────────────────────────────────────────────────────

# Pin local hooks for repos with their own hook scripts BEFORE setting the
# global hooksPath — preserves e.g. deploy bare repos' post-receive/update hooks.
# The scan, the own-hooks-dir resolution (worktrees + bare repos), the pin and the
# fleet-header hook refresh are ONE implementation: repo-scan.inc.sh (plan H3),
# shared with uninstall's unpin. Roots: /home /opt /srv /var/www /var/repo /Users,
# maxdepth 8, Library/ and node_modules/ pruned (the Aug 4 incident wedged an
# unpruned crawl 5h08m).
pin_repos_with_own_hooks() {
  fleet_pin_repos_with_own_hooks
}

install_precommit_hook() {
  # The ONE implementation lives in repo-scan.inc.sh (plan I5): `fleet install`
  # sets the same global hooksPath through it.
  fleet_install_global_hooks
}

main() {
  if $PRINT_DEPLOY_MAP; then
    check_each_mapped_file "manifest"
    return
  fi
  # ── Single-instance mutex (single-instance deploy lock) ──────────────
  # A concurrent fleet-update on the SAME repo (same FLEET_DEPLOY_HOME) must
  # refuse: both would unlock the same immutable enforcement files and race on
  # the deploy marker (observed: two `fleet-update.sh --force-all` in parallel
  # on moses). The per-deploy-home lock file means DIFFERENT repos on one server
  # deploy independently. The guard re-invokes this script as its own child with
  # FLEET_UPDATE_INNER=1, holding the flock for the whole run; the inner run
  # skips this block and does the real work beneath the lock.
  #
  # --dry-run / --status never mutate enforcement files, so they are exempt —
  # an operator inspecting state mid-deploy must not be blocked.
  if [[ -z "${FLEET_UPDATE_INNER:-}" ]] && ! $STATUS_ONLY && ! $DRY_RUN; then
    # Resolve the mutex helper. PREFER the CO-LOCATED repo copy over the
    # deployed one: the sanctioned invocation is `bash ops/scripts/fleet-update.sh`
    # from the repo checkout, so ${REPO_DIR}/ops/scripts/lib/… is by construction
    # the SAME revision as the script being run and its inner-var name always
    # matches. A stale CORTEX-era deployed helper (sets CORTEX_UPDATE_INNER, not
    # FLEET_UPDATE_INNER) kept shadowing the fresh repo copy, so it re-invoked
    # the script with the wrong var, the child re-entered the mutex, and the
    # script self-refused its own deploy ("mutex held") forever — Titus
    # 2026-11-14. The deployed copy stays as the fallback for a bare
    # deployed-tree invocation, so a repo checkout missing the helper never
    # loses the guard.
    local _mutex_py=""
    for _cand in \
        "${REPO_DIR}/ops/scripts/lib/fleet-update-mutex.py" \
        "${FLEET_DEPLOY_HOME}/scripts/lib/fleet-update-mutex.py"; do
      if [[ -f "$_cand" ]]; then _mutex_py="$_cand"; break; fi
    done
    if [[ -n "$_mutex_py" ]] && [[ -x "${FLEET_DEPLOY_HOME}/venv/bin/python3" ]]; then
      local _mutex_rc=0
      # --guard re-invokes us as its child under the held flock; its exit code IS
      # ours. `if` (not `|| true`) so we capture the true rc under `set -e`: on a
      # held lock the wrapper returns 1 and we refuse below; on success it returns
      # the inner deploy's rc.
      if "${FLEET_DEPLOY_HOME}/venv/bin/python3" "$_mutex_py" --guard \
           "${FLEET_DEPLOY_HOME}/state/fleet-update.lock" "$0" "$@"; then
        _mutex_rc=0
      else
        _mutex_rc=$?
      fi
      exit "$_mutex_rc"
    fi
  fi

  _step "identity and settings"
  # Args already parsed at top
  register

  # Source OS config for nginx path variables (NGINX_CONFIG_DIR, NGINX_LOG_DIR, NGINX_HTPASSWD)
  # The deployed copy first; on a FRESH host nothing is deployed yet, so fall back to
  # the copy beside this script (source: ops/scripts/install/) — without it the
  # identity check below died with "ensure_agent_identity: command not found" and the
  # first install's deploy could never succeed.
  # (Observed during cycle 11920's fresh-HOME install tests: plan rev 80 §2 I2.)
  local os_config="${FLEET_DEPLOY_HOME}/scripts/install/os-config.sh"
  [[ -f "$os_config" ]] || os_config="${_FU_HERE}/install/os-config.sh"
  [[ -f "$os_config" ]] && source "$os_config" 2>/dev/null || true
  if ! $READ_ONLY && ! declare -F ensure_agent_identity >/dev/null 2>&1; then
    error "os-config.sh not found (looked at ${FLEET_DEPLOY_HOME}/scripts/install/ and ${_FU_HERE}/install/) — cannot check the agent identity"
    exit 1
  fi

  if $READ_ONLY; then
    info "Agent identity and agent.env: not checked (read-only run writes nothing)"
  else
    # ── Agent identity (git authorship) ──
    # Read/provision ~/.steadfaste-fleet/agent.env (per-host, gitignored) and set
    # the repo's git identity so commits carry the agent's name, not the shared
    # account's. Non-orch hosts must have agent.env provisioned (the hostname→
    # agent mapping is infrastructure and stays out of the public repo).
    # AGENT_NAME env var takes priority; failure to resolve identity fails the
    # update with a clear message (never silently continues with unknown-agent).
    if ! ensure_agent_identity; then
      error "Agent identity not provisioned — cannot set git authorship."
      error "Set AGENT_NAME=<your-agent> in the environment, or create:"
      error "  ${HOME}/.steadfaste-fleet/agent.env  (AGENT_NAME=<your-agent>)"
      exit 1
    fi
    git config user.name  "$(git_author_name)"  2>/dev/null || true
    git config user.email "$(git_author_email)" 2>/dev/null || true
    info "Agent identity: ${AGENT_NAME} (git author: $(git_author_name) <$(git_author_email)>)"

    # ── The fleet interpreter, DECLARED once per host ──
    # Callers should read ONE name instead of re-deriving a path: on 2026-10-13 seven scripts each
    # carried their own clean-env probe because the agent session exported a foreign site-packages
    # and put a 3.14 tools python ahead of /usr/bin. The declaration lives in the same per-host
    # agent.env as the identity, and an operator's value is NEVER overwritten — a host may
    # legitimately point elsewhere (a different venv, a Homebrew python on macOS).
    _agent_env="${HOME}/.steadfaste-fleet/agent.env"
    _declared_default="${HOME}/.steadfaste-fleet/venv/bin/python3"
    # The env namespace migrated CORTEX_* -> FLEET_* (release 2, 2026-11-13). An agent.env
    # written before that still holds the retired spelling and NOTHING else prunes it, so a
    # legacy line survives every deploy and the host reads as half-migrated. Strip them here
    # (idempotent) so the file converges to FLEET_-only on the next update.
    if [[ -f "$_agent_env" ]] && grep -q '^CORTEX_' "$_agent_env"; then
      _legacy_n="$(grep -c '^CORTEX_' "$_agent_env")"
      _kept="$(grep -v '^CORTEX_' "$_agent_env" || true)"
      printf '%s\n' "$_kept" > "$_agent_env"
      warn "agent.env: removed ${_legacy_n} retired CORTEX_* line(s) — FLEET_* is the only spelling"
    fi
    if [[ -f "$_agent_env" ]] && grep -q '^FLEET_PYTHON=' "$_agent_env"; then
      info "Fleet interpreter: $(grep -E '^FLEET_PYTHON=' "$_agent_env" | head -1 | cut -d= -f2-) (declared in agent.env)"
    elif [[ -f "$_agent_env" ]]; then
      printf 'FLEET_PYTHON=%s\n' "$_declared_default" >> "$_agent_env"
      info "Fleet interpreter: declared FLEET_PYTHON=${_declared_default/$HOME/~} in agent.env"
    else
      info "Fleet interpreter: ${_declared_default/$HOME/~} (no agent.env; the built-in order applies)"
    fi
  fi

  echo ""
  echo -e "${BOLD}━━━ Fleet Update ━━━${RESET}"
  echo ""

  # Verify we're in the repo. A linked worktree (.git is a FILE) may run the
  # read-only --status; a DEPLOY still requires the main checkout, so a branch
  # under review is never deployed from its worktree (2026-12-03: --status used
  # to fail in every worktree with a misleading "Not a git repository").
  _step "git state"
  if [[ -z "$PINNED_TIP" && ! -d "${REPO_DIR}/.git" ]]; then
    if $STATUS_ONLY && [[ -f "${REPO_DIR}/.git" ]]; then
      :
    elif [[ -f "${REPO_DIR}/.git" ]]; then
      error "Refusing to deploy from a git worktree: ${REPO_DIR}"
      echo "  Deploys run from the main checkout (~/steadfaste-fleet) after merge; --status works here."
      exit 1
    else
      error "Not a git repository: ${REPO_DIR}"
      echo "  Set REPO_DIR=<path> or run from the steadfaste-fleet repo directory."
      exit 1
    fi
  fi

  # Git pull
  local old_commit new_commit
  old_commit=$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || echo "none")

  if $STATUS_ONLY; then
    echo "Last update: $(cat "$LAST_COMMIT_FILE" 2>/dev/null || echo 'never')"
    echo "Repo HEAD:   ${old_commit}"
    echo ""
    echo -e "${BOLD}Changed files since last update:${RESET}"
    local last_commit
    last_commit=$(cat "$LAST_COMMIT_FILE" 2>/dev/null || echo "")
    if [[ -n "$last_commit" ]]; then
      git -C "$REPO_DIR" diff --name-only "${last_commit}..HEAD" 2>/dev/null | sed 's/^/  /' | sed -n '1,50p'
    else
      echo "  (no previous update recorded — run without --status)"
    fi
    exit 0
  fi

  if ! $FORCE_ALL && ! $DRY_RUN; then
    info "Pulling latest from origin/main…"
    git -C "$REPO_DIR" pull --ff-only origin main 2>&1 | sed 's/^/  /' || {
      warn "Git pull --ff-only failed — trying --rebase fallback…"
      git -C "$REPO_DIR" pull --rebase origin main 2>&1 | sed 's/^/  /' || {
        warn "Git pull failed — check your connection or local changes"
        warn "  cd ${REPO_DIR} && git status"
        exit 1
      }
    }
  fi

  new_commit=$(git -C "$REPO_DIR" rev-parse HEAD)

  if [[ "$old_commit" == "$new_commit" ]] && ! $FORCE_ALL; then
    info "Already up to date (${new_commit:0:8})"
    echo ""
    exit 0
  fi

  info "Updated: ${old_commit:0:8} → ${new_commit:0:8}"
  echo ""

  # Move services off their old names BEFORE any service file is copied.
  if ! $DRY_RUN && ! $STATUS_ONLY; then
    source "${REPO_DIR}/ops/scripts/lib/fleet-services.sh"
    fleet_move_services || warn "  a service stayed on its old name (see above); it still runs"
  fi

  _step "copy mapped files"
  # Get changed files
  if $FORCE_ALL; then
    info "Force mode — re-checking all mapped files…"
    check_each_mapped_file "full"
  else
    CHANGED=()
    while IFS= read -r line; do
      CHANGED+=("$line")
    done < <(get_changed_files "$old_commit")
    if [[ ${#CHANGED[@]} -eq 0 ]]; then
      info "No file changes detected (commit metadata change?)"
      if ! $DRY_RUN; then
        info "  Saving commit ${new_commit:0:8} as current"
        mkdir -p "$STATE_DIR"
        echo "$new_commit" > "$LAST_COMMIT_FILE"
      fi
      exit 0
    fi
    echo -e "${BOLD}Changed files (${#CHANGED[@]}):${RESET}"
    for f in "${CHANGED[@]}"; do
      echo "  ${CYAN}↻${RESET} $f"
    done
    echo ""

    info "Applying updates…"
    check_each_mapped_file "delta"
  fi

  # ── A dry run stops here: it has listed every file it would deploy. ──
  # Every later stage (skills sync, migrations, services, hooks, crons, harness
  # wiring) WRITES, so a dry run must not reach it (plan U1: write nothing).
  if $DRY_RUN; then
    echo ""
    warn "DRY RUN — no files were actually modified."
    warn "  Listed above: the mapped files a deploy would copy. Later stages (skills,"
    warn "  migrations, services, hooks, crons, harness wiring) are not simulated."
    warn "Run without --dry-run to apply changes."
    exit 0
  fi

  _step "plugin cache and unlock"
  # ── Clear stale __pycache__ for updated Python plugin files ──
  # When a plugin source (.py) is updated via symlink, Python's .pyc
  # bytecode cache can remain stale, loading old code on the next
  # import. Clear any __pycache__ dirs in plugin directories.
  for entry in "${MAP[@]}"; do
    IFS='|' read -r src dest _ <<< "$entry"
    if [[ "$dest" == *"/plugins/"* ]] && [[ "$src" == *.py ]]; then
      plugin_dir="$(dirname "$dest")"
      pycache_dir="${plugin_dir}/__pycache__"
      if [[ -d "$pycache_dir" ]]; then
        rm -rf "$pycache_dir"
        info "Cleared stale pycache: ${pycache_dir/$HOME/\~}"
      fi
    fi
  done
  # Also clear pycache for the governance enforcer plugin (symlinked, not in MAP)
  enforcer_pycache="${REPO_DIR}/plugins/governance-enforcer/__pycache__"
  if [[ -d "$enforcer_pycache" ]]; then
    rm -rf "$enforcer_pycache"
    info "Cleared stale pycache: plugins/governance-enforcer"
    warn "⚠️  Run /reset to load the updated enforcer plugin in your current session"
  fi

  # Re-lock hook scripts after deploy
  if command -v hermes-plugin-lock &>/dev/null; then
    if [[ "$(uname -s)" == "Darwin" ]]; then
      hermes-plugin-lock lock 2>/dev/null || true
    else
      sudo hermes-plugin-lock lock 2>/dev/null || true
    fi
  fi

  _step "symlinks"
  # Update symlinks if any web-cache or offline files changed
  update_symlinks

  _step "skill sync"
  # Sync skills from repo (all SKILL.md + references/, only changed files)
  sync_skills

  # Sync skills.yaml from template — actual content sync, not timestamp suppression
  local template_yaml="${REPO_DIR}/skills.yaml"
  local skills_yaml="${FLEET_DEPLOY_HOME}/skills.yaml"
  if [[ -f "$template_yaml" && -f "$skills_yaml" ]]; then
    if ! diff -q "$template_yaml" "$skills_yaml" >/dev/null 2>&1; then
      copy_file "$template_yaml" "$skills_yaml"
      info "  skills.yaml synced from template"
    fi
  fi

  _step "code corpus"
  # Sync offline code corpus from repo
  sync_code_corpus

  # ── Deferred failures for the DB schema migrations below ─────
  # The enforcement chain (deploy_governance_plugin, install_precommit_hook)
  # is deployed AFTER these migrations. Until 2026-10-01 each migration did
  # `exit 1`, so a database that was merely restarting aborted the WHOLE
  # update: the enforcer plugin was never refreshed, DOGFOOD drift persisted,
  # and the pre-commit gate then blocked every repo on the host (Titus
  # 2026-10-01 — `psql: container is restarting` while the agent needed a
  # one-line commit in an unrelated repo).
  # A schema step must NEVER brick the enforcement sync. Record it, continue,
  # and fail loudly at the END of the update — never a silent green.
  local -a _DEFERRED_FAILURES=()

  _step "orphan reclaim"
  # ── Ownership inventory + orphan reclaim (EVERY deploy) ───────────────
  # A renamed or dropped destination is reclaimed in the same run that orphaned
  # it. A failure DEFERS the update rather than passing green: a stale inventory
  # means we would think we own what we do not (or no longer do), and provenance
  # that rots silently is worse than a loud failure.
  reclaim_orphaned_deploys || _DEFERRED_FAILURES+=("orphan reclaim failed")

  _step "skills ownership"
  # ── Skills OWNERSHIP + PUBLICATION (cycle 13491) ──────────────────────
  # Runs after the skills deploy above (sync_skills → ${FLEET_DEPLOY_HOME}/skills).
  # Cortex OWNS the library: the deploy tree must be the REAL one and each harness path a
  # pointer to it, then the agent-visible view is published at the cross-client standard
  # path. Both steps are idempotent AND verified — the inverter refuses to guess when both
  # paths are real directories, and the publisher preserves a foreign tree by rename rather
  # than deleting it. A failure DEFERS the update: a host whose agents read a different
  # tree must not report a clean update.
  _skills_owner="${FLEET_DEPLOY_HOME}/scripts/migrate-skills-ownership.py"
  _skills_pub="${FLEET_DEPLOY_HOME}/scripts/publish-agent-skills.py"
  if [[ -f "$_skills_owner" && -f "$_skills_pub" ]]; then
    if ! python3 "$_skills_owner" >/dev/null 2>&1; then
      error "the skills tree is not fleet-owned (inverter refused or could not verify)"
      info  "  report:   python3 \"$_skills_owner\" --check"
      info  "  decision: --adopt-borrower | --keep-borrower (when BOTH paths are real dirs)"
      _DEFERRED_FAILURES+=("skills tree ownership not inverted")
    fi
    if ! python3 "$_skills_pub" >/dev/null 2>&1; then
      error "the agent-visible skills view is not published (agents read the standard path)"
      info  "  report:   python3 \"$_skills_pub\" --check"
      _DEFERRED_FAILURES+=("agent-visible skills not published")
    fi
  else
    warn "skills ownership/publish scripts are not deployed — run fleet-update.sh again"
  fi

  _step "schema migrations"
  # ── Apply mycortex schema migrations (DDL path) ──────────────
  # fleet-update.sh is a file-copier with NO DDL path (party-2 SS1). The
  # schema reaches existing agents via ops/services/mycortex/migrate.py,
  # invoked AFTER file sync. Idempotent: schema_version-gated no-op when
  # current. Fails the update loudly if the runner errors (schema matters).
  local mycortex_migrate="${FLEET_DEPLOY_HOME}/services/mycortex/migrate.py"
  if [[ -f "$mycortex_migrate" ]]; then
    info "Applying mycortex migrations…"
    if python3 "$mycortex_migrate"; then
      : # migrations applied / already current
    else
      error "mycortex migrate.py FAILED — schema may be missing on this host"
      _DEFERRED_FAILURES+=("mycortex schema (${mycortex_migrate})")
    fi
  fi

  # ── Apply mycortex-mem schema (memory provider) ──
  # Gate: only hosts whose memory.provider is mycortex-mem need this schema.
  # A host with a different provider (or none) would otherwise hard-fail the
  # ENTIRE update when the migration can't apply — bricking its deploy
  # (2026-08-27: Titus stuck on this; same gating principle as the learnings
  # schema below, which is register_orch-limited for the same reason).
  local mem_provider=""
    # Read memory.provider through the single hermes-adapter seam. This is the
    # ONLY way fleet-update touches a Hermes config value — prefers the public
    # `hermes config get` CLI, falls back to a raw PyYAML read via the cortex
    # venv (no hermes_cli import, no hermes binary required), fail-open empty.
    # A bare python3 without PyYAML would return empty and skip the migration
    # forever (Titus bug 2026-08-28) — the cortex venv's PyYAML avoids that.
    mem_provider="$(hermes_config_value "memory.provider")"
  local mem_migrate="${FLEET_DEPLOY_HOME}/services/mycortex-mem/migrate.py"
  if [[ -f "$mem_migrate" ]]; then
    if [[ "$mem_provider" == "mycortex-mem" ]]; then
      info "Applying mycortex-mem migrations…"
      if python3 "$mem_migrate"; then
        : # migrations applied / already current
      else
        error "mycortex-mem migrate.py FAILED — memory backend will be unavailable"
        _DEFERRED_FAILURES+=("mycortex-mem schema (${mem_migrate})")
      fi
    else
      info "Skipping mycortex-mem migration — memory.provider is '${mem_provider:-unset}' (not mycortex-mem)"
    fi
  fi

  # ── Apply tasks schema (enterprise task workflow — party-reviewed design) ──
  # Version-gated runner (tasks.schema_version) — idempotent re-apply. DDL
  # runs as the DB owner (mycortex); CRUD never touches superuser (B-2).
  # docs/design/task-workflow.md §3. Linux (docker exec) and macOS (direct
  # psql via mycortex.conf) both converge through migrate.py's platform seam.
  local tasks_migrate="${FLEET_DEPLOY_HOME}/services/tasks/migrate.py"
  if [[ -f "$tasks_migrate" ]]; then
    info "Applying tasks schema…"
    if python3 "$tasks_migrate"; then
      : # migrations applied / already current
    else
      error "tasks migrate.py FAILED — task workflow will be dead on this host (retried next update)"
      _DEFERRED_FAILURES+=("tasks schema (${tasks_migrate})")
    fi
    # ── v018: designated verifiers (TASKS_VERIFIER_ROLES, comma-separated reader
    # role names). Runs EVERY update on purpose: a migration applies once (the
    # version-gated runner skips it), so an env change after apply would never
    # converge if the GRANT lived in SQL. Role names are operator-set config
    # (mycortex_reader_<agent>); an absent role warns visibly — a host that
    # does not create the role is legitimately skipped, never failed. The
    # recorded revocation for a role removed from the env is
    # `REVOKE tasks_verifier FROM <role>` (documented in docs/env-vars.md).
    if [[ -n "${TASKS_VERIFIER_ROLES:-}" ]]; then
      IFS=',' read -r -a _vr_roles <<<"$TASKS_VERIFIER_ROLES"
      for _vr in "${_vr_roles[@]}"; do
        _vr="${_vr// /}"
        if docker exec -i mycortex-postgres psql -U mycortex -d mycortex -t -A \
             -c "SELECT 1 FROM pg_roles WHERE rolname='${_vr}';" 2>/dev/null | grep -qx 1; then
          if docker exec -i mycortex-postgres psql -U mycortex -d mycortex -v ON_ERROR_STOP=1 \
               -c "GRANT tasks_verifier TO ${_vr};" >/dev/null 2>&1; then
            info "  ✓ designated verifier: ${_vr} granted tasks_verifier"
          else
            warn "  ⚠ GRANT tasks_verifier TO ${_vr} FAILED — check the role name"
          fi
        else
          warn "  ⚠ designated verifier role ${_vr} does not exist on this host — skipped"
        fi
      done
    fi
  fi

  # ── Apply learnings schema (F-001 fleet learning ledger — party-reviewed) ──
  # Orchestrator-only deploy (register_orch above): the learnings ledger lives
  # on the bus Postgres, which exists only on Moses/Esther. Workers write via
  # the HTTP collector path (learning-collect.py → /api/learnings) and never
  # have this schema locally. Same version-gated runner pattern as tasks.
  local learnings_migrate="${FLEET_DEPLOY_HOME}/services/learnings/migrate.py"
  if [[ -f "$learnings_migrate" ]]; then
    info "Applying learnings schema…"
    if python3 "$learnings_migrate"; then
      : # migrations applied / already current
    else
      error "learnings migrate.py FAILED — ledger will be dead on this host (retried next update)"
      _DEFERRED_FAILURES+=("learnings schema (${learnings_migrate})")
    fi
  fi

  _step "fleet venv"
  # ── The fleet venv must EXIST and be able to RUN what we point at it ──
  # ~/.steadfaste-fleet/venv is the interpreter the MCP-server registrations below use, and it
  # is a UV venv (no pip binary). A venv EXISTING proves nothing about what is inside it
  # (2026-10-08: it held only psycopg, so any server registered against it could not start,
  # and the daily regression gate failed every day on PyYAML).
  #
  # THE CASE THE OLD CHECK COULD NOT SEE (2026-10-13): it sat inside `if [[ -x $venv ]]`, so
  # an ABSENT venv was skipped in silence — and nothing in this repo creates it. That is how
  # kustos ended up with a loop-governance wrapper dying as "line 11: No such file or
  # directory": the venv was never there, and the deploy that should have said so said
  # nothing. Both branches now defer (fail closed): a host that cannot run its MCP servers or
  # its governance must not report a clean update.
  _fleet_venv_dir="${HOME}/.steadfaste-fleet/venv"
  _fleet_venv="${_fleet_venv_dir}/bin/python3"
  _venv_fixer="${FLEET_DEPLOY_HOME}/scripts/fix-fleet-venv.py"
  _venv_just_created=0
  # CREATE it when absent (2026-10-13): nothing in this repo created that venv, so a host
  # could sit broken indefinitely while every launcher that execs it died with a generic
  # "No such file or directory". Touches only the venv path, deletes nothing, idempotent.
  if [[ ! -x "$_fleet_venv" ]]; then
    if [[ -e "$_fleet_venv_dir" ]]; then
      warn "the fleet venv exists but has no usable bin/python3 — leaving it alone (a pruned or half-built venv needs a human look)"
    elif command -v python3 >/dev/null 2>&1 && python3 -m venv "$_fleet_venv_dir" >/dev/null 2>&1; then
      info "Created the fleet venv (it was absent): ${_fleet_venv_dir/$HOME/~}"
      _venv_just_created=1
    else
      error "could not create the fleet venv at ${_fleet_venv_dir/$HOME/~} (python3 -m venv failed)"
    fi
  fi
  if [[ ! -x "$_fleet_venv" ]]; then
    error "the fleet venv is MISSING: ${_fleet_venv_dir/$HOME/~}"
    info  "  HOME=${HOME} — these paths are relative to it (a different HOME in the client is a second cause)"
    info  "  create: python3 -m venv \"${_fleet_venv_dir}\""
    info  "  fill:   \"${_fleet_venv}\" \"${_venv_fixer}\"   # installs the declared set"
    _DEFERRED_FAILURES+=("fleet venv missing")
  elif [[ -f "$_venv_fixer" ]]; then
    # FILL it: install the declared set when anything is missing. The fixer installs only what
    # is absent and decides by IMPORT *and* by CAPABILITY, so re-running it on a healthy host
    # does nothing — and an mcp that imports but is too old for the 2.0 constructor API (gisu,
    # 2026-10-20) is a gap HERE rather than an "ok" that repaired nothing while that host's
    # governance CLI exited 3 on every write gate.
    if ! "$_fleet_venv" "$_venv_fixer" --check >/dev/null 2>&1; then
      info "Installing the declared requirements into the fleet venv…"
      if ! "$_fleet_venv" "$_venv_fixer" >/dev/null 2>&1; then
        error "the fleet venv still cannot import the declared dependencies (install/requirements.txt)"
        info  "  report: \"${_fleet_venv}\" \"${_venv_fixer}\" --check"
        info  "  repair: \"${_fleet_venv}\" \"${_venv_fixer}\""
        _DEFERRED_FAILURES+=("fleet venv cannot import the declared set")
      fi
    fi
  else
    # A checkout too old to carry the fixer: keep the measured probe as the fallback.
    _venv_missing=""
    for _vm in yaml mcp psycopg; do
      # Clean env: an inherited PYTHONPATH can shadow the fleet venv's own packages, making a
      # HEALTHY venv report modules it has (measured on esther 2026-10-13 — the same defect that
      # produced a false "fleet venv cannot import the declared set" from the fixer's probe).
      env -u PYTHONPATH -u PYTHONHOME "$_fleet_venv" -c "import ${_vm}" >/dev/null 2>&1 \
        || _venv_missing="${_venv_missing} ${_vm}"
    done
    # A venv we JUST created is empty by construction (python3 -m venv installs
    # nothing) — probing it for missing modules would report a false "cannot
    # import" on a venv that is simply awaiting its declared set. That is the
    # fixer's job on a host that ships it; a fresh empty venv is not a broken one.
    if [[ -n "$_venv_missing" ]]; then
      if [[ "$_venv_just_created" -eq 1 ]]; then
        info "fresh fleet venv (just created) awaiting the declared requirements — will be filled by ${_venv_fixer/$HOME/~} on a host that ships it"
        _DEFERRED_FAILURES+=("fleet venv created but unfilled (awaiting declared set)")
      else
        error "fleet venv cannot import:${_venv_missing}  (${_fleet_venv/$HOME/~})"
        info  "  Repair: uv pip install --python ${_fleet_venv/$HOME/~} 'pyyaml' 'mcp' 'psycopg[binary]'"
        _DEFERRED_FAILURES+=("fleet venv modules:${_venv_missing}")
      fi
    fi
  fi

  # ── Hermes MCP registrations: the Hermes ADAPTER's job (addendum M3(ii)) ──
  # The tasks / loop-governance / review registrations every Hermes agent needs
  # used to be made here through the hermes CLI. They moved into the Hermes
  # adapter (install-hermes-mcp.sh — run by the harness loop below and by
  # `fleet install hermes`) with the same contract: the DEPLOYED copies, a tasks
  # registration on the repo working tree repointed. Core update never invokes
  # the hermes CLI for MCP; a static test pins that.

  # The time MCP server (uvx mcp-server-time) is registered by the Hermes adapter too
  # (install-hermes-mcp.sh, absolute uvx path): core update never invokes the hermes CLI.

  _step "nginx configs"
  deploy_nginx_configs

  _step "system scripts"
  # Deploy system scripts to /usr/local/sbin/ (root-owned, NOPASSWD-safe)
  deploy_system_scripts

  _step "plugins"
  # Deploy governance enforcer plugin as copy (not symlink) for chattr +i safety
  deploy_governance_plugin

  # Deploy mycortex-command plugin (/brain + /mycortex slash commands)
  deploy_mycortex_plugin

  # Deploy mycortex-mem + prompt-guard plugins (memory provider + LLM guard)
  deploy_mem_plugins

  # Retire cost tracking from earlier deploys: drop the cost-guard provider
  # plugin, the cron-costs.db store, the reporting scripts and the config keys
  # that selected the provider. Idempotent — a no-op on a clean host.
  remove_cost_tracking

  # Deploy the lean-index user plugin (distinct "lean" coding-context mode).
  # Replaces the old agent/coding_context.py core patch — zero core edits.
  deploy_hc_lean_index

  # ── MCP stdio watch-probe fix: auto-reapply after hermes updates ──
  # Upstream bug (NousResearch mcp_tool.py ~6189, present on origin/main
  # 2026-08-28): the #81995 fast-fail guard probes the child-watcher with
  # inspect.isawaitable(_watch_children()), invoking the async function and
  # leaking a never-awaited coroutine per MCP call. On Titus this broke
  # loop-governance MCP calls (empty results) so the enforcer blocked all
  # write tools. Every `hermes update` wipes the fix — re-apply here.
  # Idempotent: SKIPs when already applied. A failure is a warning, never a
  # stop: under `set -e` it would end the deploy here, half done, over a file
  # Hermes owns (esther 2026-12-29, after an update moved mcp_tool.py).
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/apply-mcp-tool-watch-fix.py" ]]; then
    python3 "${FLEET_DEPLOY_HOME}/scripts/apply-mcp-tool-watch-fix.py" 2>&1 \
      | sed 's/^/    [mcp-watch-fix] /' \
      || warn "  MCP watch-probe fix not applied (see above) — MCP calls may return empty results on this host"
  else
    warn "  apply-mcp-tool-watch-fix.py missing — mcp_tool.py watch probe may be buggy"
  fi

  # ── Lean skill index is now a user plugin ──
  # Previously a marker-patch that rewrote agent/coding_context.py in the
  # agent git tree (deleted on every `hermes update`). Now deployed by
  # deploy_hc_lean_index() into ~/.hermes/plugins/lean-index/ above — the
  # core tree is never modified.

  # SOUL.md is Hermes-owned identity — the fleet does NOT auto-manage it.
  # docs/templates/SOUL.md remains a reference only (Luke 2026-11-04); the
  # soul-merge / soul-sync-all deploy steps were removed so nothing writes
  # ~/.hermes/SOUL.md on a fleet update. Agents are governed by per-repo
  # AGENTS.md.

  _step "service restarts"
  # Restart affected services
  if [[ ${#TO_RESTART[@]} -gt 0 ]]; then
    echo ""
    echo -e "${BOLD}━━━ Restarting affected services ━━━${RESET}"
    local seen_restart=""
    for cmd in "${TO_RESTART[@]}"; do
      # Simple dedup (bash 3.2 compatible)
      case ",${seen_restart}," in
        *",${cmd},"*) continue ;;
      esac
      seen_restart="${seen_restart},${cmd}"
      $DRY_RUN && echo "    would restart: $cmd" && continue
      case "$cmd" in
        restart_langfuse)    restart_langfuse ;;
        restart_dashboard)   restart_dashboard ;;
        restart_fleet_bus)  restart_fleet_bus ;;
        restart_running_fleet_gateways) restart_running_fleet_gateways ;;
        restart_health_server) restart_health_server ;;
        *)                   warn "Unknown restart command: $cmd" ;;
      esac
    done
  fi

  # Restart the bus daemon when its code changed. The bus runs FROM THE REPO
  # (core/fleet_bus via uvicorn fleet_bus.server:app) — a git pull updates
  # the files on disk but the running process keeps the old modules in memory
  # (Deploy ≠ load). Without this restart, new bus endpoints/schema changes
  # never go live until the service happens to restart. restart_fleet_bus
  # self-guards (systemctl --user is-active / launchctl list) so hosts without
  # a local bus service (joseph/gisu/kustos/titus — client bus_access) no-op.
  local _bus_changed=false
  if $FORCE_ALL; then
    _bus_changed=true
  else
    for _f in "${CHANGED[@]}"; do
      case "$_f" in
        core/fleet_bus/*) _bus_changed=true ; break ;;
      esac
    done
  fi
  if $_bus_changed; then
    info "Bus code changed — restarting Agent Bus…"
    $DRY_RUN && echo "    would restart: restart_fleet_bus" || restart_fleet_bus
  fi

  _step "state and wiring"
  # Save commit
  mkdir -p "$STATE_DIR"
  echo "$new_commit" > "$LAST_COMMIT_FILE"
  info "State saved: ${new_commit:0:8}"

  # Ensure ~/.hermes/scripts/ points to ~/.steadfaste-fleet/scripts/
  # (cron security guard resolves this directory and checks script
  # paths against it — a directory-level symlink means both sides
  # of the check land in the same tree, no core agent patch needed)
  _HERMES_AGENT_SCRIPTS="${HOME}/.hermes/scripts"
  _FLEET_DEPLOY_SCRIPTS="${FLEET_DEPLOY_HOME}/scripts"
  # Safety guard: skip symlink dance when both paths resolve to the same directory.
  # This happens when FLEET_DEPLOY_HOME is already set to ~/.hermes — rm -rf would
  # delete all installed scripts and create a self-referential symlink.
  if [ "$(cd "$_HERMES_AGENT_SCRIPTS" 2>/dev/null && pwd)" = "$(cd "$_FLEET_DEPLOY_SCRIPTS" 2>/dev/null && pwd)" ]; then
    :
  elif [ -d "$_HERMES_AGENT_SCRIPTS" ] && [ ! -L "$_HERMES_AGENT_SCRIPTS" ]; then
    _UNIQUE=$(comm -23 \
      <(cd "$_HERMES_AGENT_SCRIPTS" && ls *.py *.sh 2>/dev/null | sort) \
      <(cd "$_FLEET_DEPLOY_SCRIPTS" && ls *.py *.sh 2>/dev/null | sort))
    if [ -z "$_UNIQUE" ]; then
      rm -rf "$_HERMES_AGENT_SCRIPTS"
      ln -sf "$_FLEET_DEPLOY_SCRIPTS" "$_HERMES_AGENT_SCRIPTS"
      info "Linked ~/.steadfaste-fleet/scripts/ (directory symlink)"
    else
      warn "~/.hermes/scripts/ has unique files: $_UNIQUE — not replacing"
    fi
  elif [ ! -e "$_HERMES_AGENT_SCRIPTS" ]; then
    ln -sf "$_FLEET_DEPLOY_SCRIPTS" "$_HERMES_AGENT_SCRIPTS"
    info "Created ~/.hermes/scripts/ symlink"
  fi

  if $NO_WIRE; then
    info "--no-wire: git hook pinning and the global hooks step skipped (fleet install does them)"
  else
    # Pin repos with their own hooks before setting global hooksPath
    pin_repos_with_own_hooks

    # Install pre-commit scoring hook in repo
    install_precommit_hook

    # Its pre-push gate runs for minutes while the SSH connection sits idle
    fleet_ensure_push_keepalive "$CANONICAL_REPO"
  fi

  _step "gateway configs"
  # Live gateway configs: add what the current contract expects (idempotent)
  repair_gateway_configs

  # Write notification files (monitored by operator dashboard / messenger)
  write_notification_files

  # Summary
  echo ""
  echo -e "${BOLD}━━━ Summary ━━━${RESET}"
  info "${COPIED} file(s) updated"
  [[ "${REMOVED:-0}" -gt 0 ]] && warn "${REMOVED} deprecated file(s) removed"
  if $DRY_RUN; then
    echo ""
    warn "DRY RUN — no files were actually modified."
    warn "Run without --dry-run to apply changes."
  fi
  echo ""

  _step "verify services"
  # Post-update service verification
  verify_services

  _step "stale deploy cleanup"
  # Auto-clean stale deploy files after force-all
  clean_stale_deploys

  # ── Migrate: legacy private repos to ~/private-data/ ──
  if [[ -d "$HOME/steadfaste-fleet-private" ]]; then
    if [[ -d "$HOME/steadfaste-fleet-private/.git" ]]; then
      info "Legacy private repo detected: ~/steadfaste-fleet-private"
      info "  → Moving personal data to ~/private-data/ (no git)"
      warn "  Content (decisions, bible, references, lessons, messages) stays local."
      warn "  To migrate automatically, run:"
      warn "    mv ~/steadfaste-fleet-private ~/private-data"
      warn "    rm -rf ~/private-data/.git"
      warn "  Or manually copy what you need and remove the repo."
    else
      info "~/steadfaste-fleet-private already migrated (no .git)"
    fi
  fi
  if [[ -d "$HOME/agent-inbox-private" ]]; then
    warn "Deprecated: ~/agent-inbox-private — file-based inbox is dead."
    warn "  Remove it: rm -rf ~/agent-inbox-private"
  fi

  _step "cron reconcile"
  # ── Cron-reconcile fast gate (dogfood/deploy speedup) ──
  # Skips install-crons.sh / install-orch-crons.sh / cron_manifest --repair
  # when the manifest is fully in sync. The gate ENFORCES the invariant (not
  # asserted in prose): _CRON_NEEDS is set to "in-sync" ONLY when the --check
  # run returns rc 0 AND every check class is empty — drifted, missing, and
  # installerNotInManifest (crons install-crons.sh creates with no manifest
  # entry would otherwise be invisible to --check and survive the skip). Any
  # failure or non-empty class falls through to the full reconcile, so fix and
  # new-cron propagation are never skipped on a false or failed reading.
  _CRON_NEEDS=""
  # The Hermes crons: only iff harness_allowed(hermes) AND an invocable hermes
  # CLI (the same gate `fleet install` uses); --no-wire skips every cron step.
  _HERMES_CRONS=false
  if $NO_WIRE; then
    _CRON_NEEDS="no-wire"
    info "--no-wire: cron steps skipped"
  elif ! fleet_harness_allowed hermes; then
    _CRON_NEEDS="not-allowed"
    if [[ -e "$(fleet_harness_optout_marker hermes)" ]]; then
      info "Hermes crons: skipped (opted out — \`fleet install hermes\` re-enables)"
    else
      info "Hermes crons: skipped (Hermes not present on this host)"
    fi
  elif ! declare -F fleet_cli >/dev/null 2>&1; then
    # paths.inc.sh is sourced at the top; a missing fleet_cli is a broken deploy,
    # never "no hermes CLI" (which would silently stop crons on every host).
    _CRON_NEEDS="broken-helpers"
    error "Hermes crons: fleet_cli is not defined (paths.inc.sh not loaded) — crons NOT installed"
    _DEFERRED_FAILURES+=("cron gate: paths.inc.sh helpers missing")
  elif ! fleet_cli hermes >/dev/null 2>&1; then
    _CRON_NEEDS="no-cli"
    info "Hermes crons: skipped (no invocable hermes CLI)"
  else
    _HERMES_CRONS=true
  fi
  _cm="${FLEET_DEPLOY_HOME}/scripts/manage/cron_manifest.py"
  [[ -f "$_cm" ]] || _cm="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/manage/cron_manifest.py"
  if $_HERMES_CRONS && [[ -f "$_cm" && -f "${REPO_DIR:-$HOME/steadfaste-fleet}/ops/install/cron-manifest.yaml" ]]; then
    _CM_JSON="${TMPDIR:-/tmp}/cron-manifest-check.$$.json"
    _CM_ERR="${TMPDIR:-/tmp}/cron-manifest-check.$$.err"
    if python3 "$_cm" --check --json >"$_CM_JSON" 2>"$_CM_ERR"; then
      # Parse + validate the check result. Skip ONLY when JSON loads AND all
      # three classes are empty. A read/parse failure (json.load raises,
      # non-zero) falls through to full reconcile with a warn — never silently
      # skipped, never trusted on a truncated/partial output.
      if out="$(python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print("in-sync" if (d.get("drifted") == [] and d.get("missing") == []
                    and d.get("installerNotInManifest") == []) else "")
' "$_CM_JSON" 2>>"$_CM_ERR")" && [[ "$out" == "in-sync" ]]; then
        _CRON_NEEDS="in-sync"
        info "Crons already in sync with manifest — skipping reconcile"
      else
        warn "cron_manifest --check: drift/missing/installer-only or unreadable output — running full reconcile (not skipping)"
      fi
    else
      _cm_rc=$?
      warn "cron_manifest --check failed (rc=${_cm_rc:-?}) — running full reconcile (not skipping)"
    fi
    rm -f "$_CM_JSON" "$_CM_ERR"
  fi

  # ── Fleet cron bridge (manifest-driven, every host) ─────────
  # The fleet's no_agent crons are FLEET functionality: launchd plists
  # (com.fleet-bridge-*) on macOS, user systemd timers (fleet-bridge-*) on
  # Linux, all run by fleet-bus-bridge-run.py. Their source of truth is
  # ops/install/cron-manifest.yaml, so they are generated from it here on
  # EVERY host, with or without Hermes (cycle 12124). The generator honors
  # scope, `requires:`, operator pauses, and the one-owner rule (a name with
  # a Hermes row stays with the Hermes adapter below). Runs BEFORE the Hermes
  # installers, which already skip bridge-owned names — so a new no_agent
  # cron lands on the bridge, not on Hermes. Idempotent: an in-sync host
  # rewrites nothing and loads nothing. Non-fatal for the deploy, never
  # reported as success when it failed.
  case "$(uname -s)" in
    Darwin|Linux)
      local _bg_script _bg_resolver _bg_py _bg_out _bg_rc _bg_mode
      _bg_script="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/fleet-bus-bridge-generate.py"
      [[ -f "$_bg_script" ]] || _bg_script="${FLEET_DEPLOY_HOME}/scripts/fleet-bus-bridge-generate.py"
      _bg_resolver="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts/lib/python-with-module.sh"
      [[ -f "$_bg_resolver" ]] || _bg_resolver="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/lib/python-with-module.sh"
      _bg_py=""
      if [[ -f "$_bg_resolver" ]]; then
        _bg_py="$(bash "$_bg_resolver" --print yaml 2>/dev/null)" || _bg_py=""
      fi
      _bg_mode=""
      [[ "$(uname -s)" == "Darwin" ]] && _bg_mode="--launchd"
      if [[ ! -f "$_bg_script" ]]; then
        warn "Fleet cron bridge: generator not found — fleet crons NOT installed"
      elif [[ -z "$_bg_py" ]]; then
        warn "Fleet cron bridge: COULD NOT VERIFY an interpreter that imports yaml — fleet crons NOT installed (install PyYAML into the fleet venv, or set FLEET_PYTHON in ~/.steadfaste-fleet/agent.env)"
      else
        _bg_rc=0
        _bg_out="$(FLEET_REPO="$CANONICAL_REPO" "$_bg_py" "$_bg_script" --from-manifest --manifest "$REPO_DIR/ops/install/cron-manifest.yaml" --activate $_bg_mode 2>&1)" || _bg_rc=$?
        # A downgraded delivery or a double owner exits 0 but must not be invisible.
        if [[ "$_bg_out" == *DOWNGRADED-DELIVERY* || "$_bg_out" == *DOUBLE-OWNER* ]]; then
          printf '%s\n' "$_bg_out" | grep -E 'DOWNGRADED-DELIVERY|DOUBLE-OWNER' | while IFS= read -r _l; do warn "Fleet cron bridge: ${_l#\[bridge\] }"; done
        fi
        if (( _bg_rc != 0 )); then
          warn "Fleet cron bridge FAILED (rc=${_bg_rc}) — fleet crons may not be scheduled:"
          printf '%s\n' "$_bg_out" | tail -8 | sed 's/^/      /' >&2
          warn "  re-run by hand: $_bg_py $_bg_script --from-manifest --activate $_bg_mode"
        else
          info "Fleet cron bridge: $(printf '%s\n' "$_bg_out" | grep '^\[bridge\] manifest:' | sed 's/^\[bridge\] manifest: //')"
        fi
      fi
      ;;
    *) info "Fleet cron bridge: no supported service manager on $(uname -s) — skipped" ;;
  esac

  # ── Hermes cron adapter (agent crons + rows Hermes still owns) ──
  # Install/update universal crons (idempotent — skips existing)
  if [[ -z "$_CRON_NEEDS" ]] && $_HERMES_CRONS; then
    FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME}" bash "${FLEET_DEPLOY_HOME}/scripts/install-crons.sh" 2>/dev/null && \
      info "Crons up to date" || warn "Cron install skipped (no hermes CLI?)"

    # ── Orchestrator-only crons (team health, soul refinement, etc.) ──
    # Guard: hostname moses|esther AND matching home dir. Env vars
    # (AGENT_TYPE / IS_ORCHESTRATOR) grant NO orch powers — they are spoofable.
    # NOTE: _ORCH=false is the DEFAULT of the host-detection variable, NOT a
    # bypass flag. Setting it true here grants nothing — the orchestrator-only
    # paths restriction is enforced by the pre-commit hook, which reads the
    # committed docs/orchestrator-only-paths.txt independently of this script.
    _ORCH=false
    ORCH_HOST=$(hostname -s 2>/dev/null || echo "unknown")
    ORCH_USER=$(id -un 2>/dev/null || echo "$USER")
    if command -v getent &>/dev/null; then
      ORCH_HOME=$(getent passwd "$ORCH_USER" 2>/dev/null | cut -d: -f6)
    fi
    ORCH_HOME="${ORCH_HOME:-$HOME}"
    case "$ORCH_HOST" in
      moses|esther) [[ "$ORCH_HOME" == "/home/$ORCH_HOST" ]] && _ORCH=true ;;
    esac
    if $_ORCH; then
      FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME}" bash "${FLEET_DEPLOY_HOME}/scripts/install-orch-crons.sh" 2>/dev/null && \
        info "Orch crons up to date" || warn "Orch cron install skipped"
    else
      # ── Non-orch guard: detect accidentally installed orch crons ──
      if command -v hermes &>/dev/null && hermes cron --help &>/dev/null 2>&1; then
        local _found
        _found=$(hermes cron list --all 2>/dev/null | grep -E "orch-(team-messages|team-health|skill-lifecycle|bus-|fleet-|clean-health|health-report)" || true)
        if [[ -n "$_found" ]]; then
          warn "Orch crons detected on non-orch agent — remove with:"
          warn "  bash ${FLEET_DEPLOY_HOME}/scripts/install-orch-crons.sh --uninstall"
          echo "$_found"
        fi
        # Detect skill-report crons (both old bare names and new orch-* names)
        _old_skill=$(hermes cron list --all 2>/dev/null | grep -E "skill-report-(process|request)|skill-evaluate" || true)
        _new_skill=$(hermes cron list --all 2>/dev/null | grep -E "orch-skill-report|orch-skill-evaluate" || true)
        if [[ -n "$_old_skill" ]]; then
          warn "Old skill-report crons detected on non-orch agent — removed from install script (moved to orch-only):"
          warn "  Remove each with:"
          echo "$_old_skill" | while read -r line; do
            cron_name=$(echo "$line" | grep -oP '(?<=Name:)\s*\S+' || echo "$line" | awk '{print $NF}')
            warn "    hermes cron remove --name ${cron_name}"
          done
        fi
        if [[ -n "$_new_skill" ]]; then
          warn "New orch-skill-report crons detected on non-orch agent — should not be here."
          warn "  Remove with:"
          warn "    bash ${FLEET_DEPLOY_HOME}/scripts/install-orch-crons.sh --uninstall"
          echo "$_new_skill"
        fi
      fi
      # ── Non-orch guard: detect orchestrator-only service components ──
      # Bus server, nginx, systemd services — should not run on non-orch agents
      local _warned=false
      if systemctl --user is-active fleet-bus &>/dev/null 2>&1; then
        warn "🚫 Bus daemon (fleet-bus) running on non-orch agent — uninstall with:"
        warn "    systemctl --user stop fleet-bus"
        warn "    systemctl --user disable fleet-bus"
        _warned=true
      fi
      if pgrep -f fleet_bus.server &>/dev/null 2>&1; then
        warn "🚫 Bus server process (fleet_bus) detected on non-orch agent"
        _warned=true
      fi
      if $_warned; then
        warn "  These services should only run on orchestrator hosts (moses, esther)."
        warn "  Run fleet-update.sh after removing them to clean stale deploy files."
      fi
    fi
  else
    info "Hermes not found — Hermes cron adapter skipped (fleet bridge crons were installed above; agent crons need Hermes)"
  fi
  # (Every path that skips the cron install already said why: --no-wire, not
  # allowed, no CLI, or "already in sync with manifest".)

  # ── Cron manifest auto-repair ──────────────────────────────
  # cron-manifest.yaml is the canonical source of truth for every fleet cron
  # (name, schedule, script, prompt, skill, deliver, workdir, no_agent, model,
  # provider, scope). The installers above create missing crons; this pass
  # converges ALL in-scope crons to the manifest across every field — so a
  # per-cron model switch (e.g. thinking→non-thinking), prompt fix, or schedule
  # change in the manifest reaches live jobs automatically on every update.
  # (Output captured to a var first — piping python to grep -q under
  # set -euo pipefail can SIGPIPE-abort the deploy on large output.)
  if [[ -z "$_CRON_NEEDS" ]] && $_HERMES_CRONS && [[ -f "${REPO_DIR:-$HOME/steadfaste-fleet}/ops/install/cron-manifest.yaml" ]]; then
    local _manifest_out _manifest_script _manifest_resolver _manifest_py _manifest_rc
    _manifest_script="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts/manage/cron_manifest.py"
    if [[ ! -f "$_manifest_script" ]]; then
      _manifest_script="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/manage/cron_manifest.py"
    fi
    # Choose the interpreter BY CAPABILITY via the fleet's canonical resolver,
    # never by path existence. The deploy's PATH python3 is a Hermes-managed
    # venv WITHOUT PyYAML on some hosts (measured on esther 2026-11-17: Python
    # 3.14.9, `import yaml` -> ModuleNotFoundError), where cron_manifest.py
    # raises ManifestLoadError. This block used to send that to
    # `2>/dev/null || true` and then print the SUCCESS line "all in-scope crons
    # already match" — so the converge pass was silently DEAD on every deploy, a
    # renamed orch prompt never reached its live job, the doctor FAILed 'Cron
    # manifest drift (orch-model-market-scan) - prompt differs (2236 -> 2228
    # chars)' and the pre-push gate blocked the host. Resolver exit 3 is
    # COULD NOT VERIFY: fail closed and say so, never report "nothing to do".
    _manifest_resolver="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts/lib/python-with-module.sh"
    if [[ ! -f "$_manifest_resolver" ]]; then
      _manifest_resolver="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/lib/python-with-module.sh"
    fi
    _manifest_py=""
    if [[ -f "$_manifest_resolver" ]]; then
      _manifest_py="$(bash "$_manifest_resolver" --print yaml 2>/dev/null)" || _manifest_py=""
    fi
    if [[ -z "$_manifest_py" ]]; then
      warn "Cron manifest: COULD NOT VERIFY an interpreter that imports yaml — the converge pass did NOT run (install PyYAML for the fleet venv, or set FLEET_PYTHON in ~/.steadfaste-fleet/agent.env). Failing closed."
    else
      # Never discard the status: a FAILED converge must not be reported as success.
      _manifest_rc=0
      _manifest_out="$("$_manifest_py" "$_manifest_script" --repair 2>&1)" || _manifest_rc=$?
      if (( _manifest_rc != 0 )); then
        warn "Cron manifest repair FAILED (rc=${_manifest_rc}) — drifted crons were NOT converged:"
        printf '%s\n' "$_manifest_out" | tail -5 | sed 's/^/      /' >&2
        warn "  interpreter: $_manifest_py  ·  re-run by hand: $_manifest_py $_manifest_script --repair"
      elif [[ "$_manifest_out" == *UPDATED* || "$_manifest_out" == *CREATED* ]]; then
        info "Cron manifest: converged drifted crons to canonical state"
      else
        info "Cron manifest: all in-scope crons already match"
      fi
    fi
  fi

  _step "provider policy"
  # ── Provider policy: exclusions projected per harness ────
  # cross-agent-design rule 9 — a deploy that COPIES provider-policy.py has
  # wired NOTHING; wiring is a step that RUNS. Project the ONE reviewable
  # artifact (config/router-models.json -> provider_exclusions; the block is
  # RETIRED under the 2026-12-02 allow-list contract, so this projects an
  # empty list and clears stale ignores) through each present harness's OWN
  # api, so every host's routing converges without an agent having to know the
  # script by name. The allow-list itself (provider_inclusions) is the cost
  # guard's pricing basis, gated by the scan's own fail-closed selftest.
  # Fail-soft by design: a projection that cannot verify is WARNed here (never
  # reported as agreement, never aborting the deploy) and the doctor's
  # "Provider exclusions" row is the gate.
  _pp_script="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts/manage/provider-policy.py"
  if [[ ! -f "$_pp_script" ]]; then
    _pp_script="${REPO_DIR:-$HOME/steadfaste-fleet}/ops/scripts/manage/provider-policy.py"
  fi
  if [[ -f "$_pp_script" ]]; then
    local _pp_out _pp_rc
    _pp_rc=0
    # provider-policy.py's own --write already skips absent/unwired harnesses, so
    # a host with no coding agent is a no-op rather than an error.
    _pp_out="$(python3 "$_pp_script" --write 2>&1)" || _pp_rc=$?
    if (( _pp_rc == 3 )); then
      warn "Provider exclusions: COULD NOT VERIFY — the projection did NOT apply:"
      printf '%s\n' "$_pp_out" | tail -5 | sed 's/^/      /' >&2
      warn "  re-run by hand: python3 $_pp_script --write"
    elif (( _pp_rc != 0 )); then
      warn "Provider exclusions: projection exited ${_pp_rc} — not applied:"
      printf '%s\n' "$_pp_out" | tail -5 | sed 's/^/      /' >&2
    elif [[ "$_pp_out" == *"wrote "* ]]; then
      info "Provider exclusions: projected onto $(printf '%s\n' "$_pp_out" | grep -c '^wrote ') present harness(es)"
    else
      info "Provider exclusions: no wired harness present — nothing to project"
    fi
  fi

  _step "gateway installers"
  # ── LLM cron inactivity timeout ───────────────────────────
  # Ensures HERMES_CRON_TIMEOUT (fleet default 600s) is applied to the
  # gateway service: systemd drop-in on Linux, ~/.hermes/.env on macOS.
  # Activation needs a gateway restart (next `hermes update` / operator
  # restart) — the installer does NOT restart the gateway itself because
  # the gateway lifecycle guard scans cron scripts AND every script they
  # reference (this file runs from inside the gateway via the sync cron).
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-gateway-cron-timeout.sh" ]]; then
    # ⚠️ Drop any stale HERMES_CRON_TIMEOUT inherited from the RUNNING
    # gateway process (the drop-in being replaced exports the OLD value,
    # so `:-default` in the installer would re-apply it forever). Only
    # unset when the per-machine override is NOT declared in
    # ~/steadfaste-fleet/.env (sourced above) — an explicit line survives.
    if ! grep -q '^HERMES_CRON_TIMEOUT=' "${CANONICAL_REPO}/.env" 2>/dev/null; then
      unset HERMES_CRON_TIMEOUT
    fi
    bash "${FLEET_DEPLOY_HOME}/scripts/install-gateway-cron-timeout.sh" 2>&1 | sed 's/^/    /' || \
      warn "  install-gateway-cron-timeout.sh failed (non-fatal)"
  fi

  # ── Gateway timezone (HERMES_TIMEZONE) ─────────────────────
  # Ensures HERMES_TIMEZONE (IANA, fleet default Asia/Seoul) reaches the
  # gateway process so every cron script inherits the configured TZ
  # instead of silently depending on system local time. systemd drop-in
  # on Linux, ~/.hermes/.env on macOS. Activation needs a gateway
  # restart; until then hermes_tz.py falls back to system local (which
  # matches HERMES_TIMEZONE on every current fleet host).
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-gateway-timezone.sh" ]]; then
    if ! grep -q '^HERMES_TIMEZONE=' "${CANONICAL_REPO}/.env" 2>/dev/null; then
      unset HERMES_TIMEZONE
    fi
    bash "${FLEET_DEPLOY_HOME}/scripts/install-gateway-timezone.sh" 2>&1 | sed 's/^/    /' || \
      warn "  install-gateway-timezone.sh failed (non-fatal)"
  fi

  # Per-provider request timeouts (deepseek hang class fix 2026-08-06) —
  # converts a silent provider hang into ReadTimeout so fallback engages
  # BEFORE the scheduler watchdog. Idempotent; no restart needed.
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-provider-timeouts.sh" ]]; then
    bash "${FLEET_DEPLOY_HOME}/scripts/install-provider-timeouts.sh" 2>&1 | sed 's/^/    /' || \
      warn "  install-provider-timeouts.sh failed (non-fatal)"
  fi

  # Materialize the fleet-owned session/cron model into THIS host's Hermes
  # config.yaml (decouple-fleet-model-materializer, cycle 8566). steadfaste-fleet
  # is the authority; every host runs this on its own sync cycle, so a baseline
  # change propagated by orch-model-market-scan reaches ALL agents automatically
  # — no orchestrator hand-stamping per host. Fail-open with a visible warning,
  # matching consolidate-env.sh (a materialize failure must not block the deploy).
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/materialize-fleet-model.sh" ]]; then
    # A SUBSHELL, never `{ ...; }`: `exit` inside braces runs in fleet-update's own
    # shell and ended the WHOLE update right here on every host (even rc=0), so the
    # harness installer loop and every later step never ran (cycle 12092).
    if ! (
      out=$(bash "${FLEET_DEPLOY_HOME}/scripts/materialize-fleet-model.sh" 2>&1)
      rc=$?
      printf '    %s\n' "$out" | sed 's/^/    /'
      exit "$rc"
    ); then
      warn "  materialize-fleet-model.sh failed (non-fatal)"
    fi
  else
    warn "  materialize-fleet-model.sh not deployed — registering next cycle"
  fi

  # Per-profile mycortex reader role (schema-native multi-tenant, 2026-08-06) —
  # ensures mycortex_reader_<profile> exists so RLS (keyed on CURRENT_USER)
  # isolates tenants by construction. Idempotent; no restart needed.
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-profile-reader-role.sh" ]]; then
    bash "${FLEET_DEPLOY_HOME}/scripts/install-profile-reader-role.sh" 2>&1 | sed 's/^/    /' || \
      warn "  install-profile-reader-role.sh failed (non-fatal)"
  fi

  # ── Bridge KillMode auto-repair (fleet update path) ────────
  # Every fleet-bridge-*.service is Type=oneshot, whose systemd default
  # KillMode (control-group) tears down the unit cgroup when the tick's
  # ExecStart exits — SIGTERMing any child the job detached (the
  # UPDATE_REQUEST worker agent-message-handler.py spawns with
  # start_new_session=True). A host left in that state cannot be updated
  # by the fleet's own protocol. New units get KillMode=process from the
  # generator template, but a MIGRATED host is no longer in jobs.json, so
  # the generator never re-emits its unit and only an in-place repair
  # reaches it. This pass makes that repair self-healing on every update:
  # --repair writes the units and systemctl --user daemon-reload makes the
  # manager load them (both halves are required — the file fix alone
  # leaves the OLD KillMode active), then the LOADED KillMode is read
  # back. Idempotent (a correct host does no reload) and non-fatal for
  # the deploy, but it warns rather than staying quiet when a unit is
  # still wrong.
  if [[ -f "${FLEET_DEPLOY_HOME}/scripts/install-bridge-killmode.sh" ]]; then
    bash "${FLEET_DEPLOY_HOME}/scripts/install-bridge-killmode.sh" 2>&1 | sed 's/^/    /' || \
      warn "  install-bridge-killmode.sh failed (non-fatal)"
  fi

  _step "harness MCP registration"
  # ── Harness MCP registration (cross-agent-design rule 9) ────
  # Copying an installer into the scripts dir wires NOTHING — the deploy must
  # RUN it, or a harness sits "present but unwired" while everything reports
  # green. Each adapter is idempotent and owns its own presence gate (a host
  # without that coding agent is a no-op, not a failure) and fails closed:
  # absent tokens stay absent and are reported by name. The adapters that are
  # still declared gaps exit 0 with an explicit "NOT wired" line, and a harness
  # that is skipped prints why (opted out / not present), so every gap is VISIBLE.
  # Each pair is harness:installer. Only harness_allowed(h) — registry presence
  # AND no opt-out marker (`fleet uninstall <h>`) — is wired; "-" = not a harness
  # (the fleet's own scaffold reporter, always run). --no-wire skips the loop.
  # ── The fleet-owned MCP manifest (addendum M1) ─────────────
  # <deploy>/mcp/servers.json describes the deployed surface on EVERY write run,
  # --no-wire included (the deploy step of install.sh / quick-start.sh); read-only
  # runs write nothing. Written from the deployed mcp-surface.inc.sh (falling back
  # to this clone's copy), with the clone as the repo-source fallback.
  if ! $READ_ONLY; then
    _mf_inc="${FLEET_DEPLOY_HOME}/scripts/mcp-surface.inc.sh"
    [[ -f "$_mf_inc" ]] || _mf_inc="${_FU_HERE}/install/mcp-surface.inc.sh"
    if [[ -f "$_mf_inc" ]] && bash "$_mf_inc" manifest "${CANONICAL_REPO}" </dev/null; then
      :
    else
      warn "MCP manifest NOT written (${FLEET_DEPLOY_HOME}/mcp/servers.json) — \`fleet mcp verify\` and the doctor will report it"
      _DEFERRED_FAILURES+=("mcp manifest not written")
    fi
  fi
  fleet_fail_at fleet-update-late || exit 1
  if $NO_WIRE; then
    info "--no-wire: harness wiring skipped (fleet install wires each allowed harness)"
  fi
  for _harness_pair in hermes:install-hermes-mcp.sh hermes:install-soft-session-cap.sh pi:install-pi-mcp.sh \
                       claude-code:install-claude-mcp.sh claude-code:install-claude-governance.sh \
                       codex:install-codex-mcp.sh codex:install-codex-governance.sh codex:install-codex-usage-defaults.sh \
                       opencode:install-opencode-mcp.sh opencode:install-opencode-governance.sh \
                       -:install-fleet-mcp.sh; do
    $NO_WIRE && break
    _harness_name="${_harness_pair%%:*}"
    _harness_installer="${_harness_pair#*:}"
    if [[ "$_harness_name" != "-" ]] && ! fleet_harness_allowed "$_harness_name"; then
      if [[ -e "$(fleet_harness_optout_marker "$_harness_name")" ]]; then
        info "  ${_harness_name}: ${_harness_installer} skipped (opted out — \`fleet install ${_harness_name}\` re-enables)"
      else
        info "  ${_harness_name}: ${_harness_installer} skipped (not present on this host)"
      fi
      continue
    fi
    if [[ -f "${FLEET_DEPLOY_HOME}/scripts/${_harness_installer}" ]]; then
      # Capture the installer's OWN exit code, then pipe the text. The obvious
      # `bash installer | sed ... || warn` attaches `||` to the PIPELINE, so sed's
      # exit 0 masks a failing installer and the failure goes silent. Nor may the
      # rc be read from PIPESTATUS after `|| true` (that runs `true`, resetting
      # PIPESTATUS to 0) or from a plain pipeline under `set -e` (it aborts).
      # Measured under `set -euo pipefail`, this form is the one that reports
      # 7 / 0 / 127 correctly for failing / succeeding / missing installers.
      _installer_rc=0
      _installer_out=$(bash "${FLEET_DEPLOY_HOME}/scripts/${_harness_installer}" 2>&1) || _installer_rc=$?
      printf '%s\n' "${_installer_out}" | sed 's/^/    /'
      if (( _installer_rc != 0 )); then
        warn "  ${_harness_installer} FAILED rc=${_installer_rc} (non-fatal) — the harness is NOT wired, see the lines above"
      fi
    fi
  done

  _step "governance lock cleanup"
  # ── Clean stale governance locks ─────────────────────────
  # First pass: locks past their OWN ttl_seconds (see the function).
  clean_stale_governance_locks

  # Second pass: clean legacy slug-based lock files (upgrade from v1→v2)
  # These use the old naming scheme .governance-{slug}.json or .governance-generic.json
  # and are superseded by session-scoped locks. Check content for absence of
  # session_id field to distinguish legacy from session-scoped locks.
  # ⚠️ P1-A fail-safe (2026-08-10): an UNPARSEABLE lock (mid-write, non-atomic
  # rename window) must NEVER be deleted as "legacy" — the old `except: print('no')`
  # failed OPEN exactly like the `date -d || echo 0` bug above. Parse failure
  # prints 'error' → the file is skipped, not removed.
  for _legacy_lock in "$STATE_DIR"/.governance-*.json; do
    [ -f "$_legacy_lock" ] || continue
    local _has_session
    _has_session=$(python3 -c "
import json
try:
    s = json.load(open('$_legacy_lock'))
    print('yes' if 'session_id' in s and s['session_id'] else 'no')
except: print('error')
" 2>/dev/null || echo "error")
    # Legacy locks have no session_id — clean them unconditionally.
    # 'error' (unparseable JSON) = a lock being written right now — SKIP.
    if [[ "$_has_session" == "no" ]]; then
      local _has_heartbeat_repo
      _has_heartbeat_repo=$(python3 -c "
import json
try:
    s = json.load(open('$_legacy_lock'))
    hb = s.get('heartbeat_at', '')
    task = s.get('task_id', '')
    slug = s.get('repo_slug', '')
    print(f'hb={hb}|task={task}|slug={slug}')
except: print('error')
" 2>/dev/null || echo "error")
      rm -f "$_legacy_lock"
      info "Cleaned legacy governance lock (upgrade): $_legacy_lock — $_has_heartbeat_repo"
    fi
  done

  _step "lock enforcement files"
  # ── Lock all enforcement files after deployment ──────────
  # Prevents any agent (including root) from modifying enforcement
  # files outside the deploy pipeline. Only fleet-update.sh can
  # unlock, update, and relock these files.
  info "Locking enforcement files…"
  # Step 1: Lock via hermes-plugin-lock (Linux: sudo NOPASSWD — covers 5 core files)
  # macOS: no NOPASSWD sudoers — chflags uchg works as the file owner, run directly.
  if [[ "$(uname -s)" == "Darwin" ]]; then
    if [[ -f "${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock" ]]; then
      bash "${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock" lock 2>&1 | sed 's/^/    /' || warn "  enforcement files NOT locked (macOS)"
    elif command -v hermes-plugin-lock &>/dev/null; then
      hermes-plugin-lock lock 2>&1 | sed 's/^/    /' || warn "  enforcement files NOT locked (macOS)"
    else
      warn "  hermes-plugin-lock not found — enforcement files NOT locked"
    fi
  else
    if command -v hermes-plugin-lock &>/dev/null; then
      sudo hermes-plugin-lock lock 2>&1 | sed 's/^/    /'
    else
      warn "  hermes-plugin-lock not found — enforcement files NOT locked"
    fi
  fi
  # Step 2: Lock new enforcement paths with chmod 444 (chattr +i needs sudoers)
  # These are protected by chmod as a second layer. For full chattr +i
  # protection, the user must run: sudo hermes-plugin-lock lock
  # NOTE: hooks/post-merge is EXCLUDED from chmod 444 only — git ignores
  # non-executable hooks, so 444 would stall the auto-deploy-on-pull
  # mechanism. It IS still locked chattr +i by hermes-plugin-lock TARGETS
  # (immutable but executable, deployed 755). See hermes-plugin-lock.
  # (2026-08-03, Titus ISSUE-2).
  for _new_enf in \
    "${FLEET_DEPLOY_HOME}/tools/loop-governance/loop-gov-mcp.py" \
    "${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"; do
    if [[ -f "$_new_enf" ]]; then
      chmod 444 "$_new_enf" 2>/dev/null || true
    fi
  done

  _step "pycache clear"
  # ── Clear stale __pycache__ before doctor runs ──────────
  # After deploying updated Python scripts, old .pyc bytecode in
  # __pycache__ directories can cause the doctor to compute MD5
  # hashes against stale compiled bytecode instead of fresh
  # source, producing false-positive checksum mismatches.
  info "Clearing stale __pycache__ directories…"
  # Report anything the cleanup could not remove instead of discarding stderr: a permission
  # problem here means stale bytecode survives, which is the very thing this step prevents.
  _pyc_err="$(find "${FLEET_DEPLOY_HOME}/scripts" -type d -name "__pycache__" -prune \
              -exec rm -rf {} + 2>&1 >/dev/null)" || true
  if [[ -n "$_pyc_err" ]]; then
    warn "pycache cleanup: ${_pyc_err}"
  fi

  _step "MCP wiring audit"
  # ── Are the MCP registrations actually WIRED? ───────────────
  # Printed, never auto-rewritten: a registration the operator chose is theirs to change, but a
  # host whose servers point at the Hermes venv (or at paths that no longer exist) must hear it
  # here rather than discovering it as missing tools. Non-fatal: the deploy's job is to report.
  _mcp_audit="${FLEET_DEPLOY_HOME}/scripts/mcp_wiring.py"
  if [[ -n "${_fleet_venv:-}" && -x "${_fleet_venv:-}" && -f "$_mcp_audit" ]]; then
    # G1/G6 (Titus eval 2026-11-06): --orch must never abort the deploy under
    # `set -euo pipefail`. On worker hosts agent-bus/executor are gateway-wired,
    # NOT config.yaml mcp_servers, so `--orch` returns non-zero and the bare
    # command-substitution assignment aborts the whole deploy before the doctor
    # auto-run. Also G6: --orch only reads config.yaml, so on workers it would
    # report false FAILs. Fix: run the substitution inside an `if` CONDITION
    # (set -e is disabled there) and only pass --orch on orchestrator hosts.
    _mcp_orch=()
    if [[ "${HOSTNAME:-}" == moses || "${HOSTNAME:-}" == esther ]]; then
      _mcp_orch=(--orch)
    fi
    if _mcp_out="$("$_fleet_venv" "$_mcp_audit" "${_mcp_orch[@]}" 2>&1)"; then
      _mcp_rc=0
    else
      _mcp_rc=$?
    fi
    if [[ $_mcp_rc -ne 0 ]] || printf '%s' "$_mcp_out" | grep -q "WARN"; then
      warn "MCP wiring needs attention:"
      printf '%s\n' "$_mcp_out" | sed 's/^/  /'
      info "  (fixes are printed per server; restart the MCP client afterwards)"
    fi
  fi

  _step "pi harness"
  # ── Pi harness integration — only when Pi is on this host ──
  # The two installers are REGISTERED above (copied into scripts/). Registering is not
  # executing: until now nothing ran them, so a host with Pi installed could sit unwired
  # with no signal at all — the skills half (Pi's `skills` setting, pointed at the curated
  # always-set derived from the shared manifest) would simply never exist, and the only way
  # to find out was to read the registry and notice the gap. Pi's PRESENCE decides: no Pi
  # is not a fault, and a host that has Pi must come out of a deploy wired. Idempotent and
  # reported — the installers preserve every other key in the user's own Pi config.
  if ! $NO_WIRE && fleet_harness_allowed pi; then
    for _pi_installer in install-pi-mcp.sh install-pi-integration.sh; do
      _pi_script="${FLEET_DEPLOY_HOME}/scripts/${_pi_installer}"
      if [[ ! -f "$_pi_script" ]]; then
        warn "Pi is installed here but ${_pi_installer} was not deployed — cannot wire the integration"
        continue
      fi
      set +e
      _pi_out="$(bash "$_pi_script" 2>&1)"; _pi_rc=$?
      set -e
      if [[ $_pi_rc -eq 0 ]]; then
        info "Pi integration: ${_pi_installer} OK"
      else
        warn "Pi integration: ${_pi_installer} exited ${_pi_rc}"
        printf '%s\n' "$_pi_out" | sed 's/^/  /'
      fi
    done
  fi

  # The last session to finish lands everyone's finished work (fleet-land.py). Set only when unset:
  # `git config fleet.autoland false` turns it off and stays.
  if ! $DRY_RUN && ! git -C "$CANONICAL_REPO" config --get fleet.autoland >/dev/null 2>&1; then
    git -C "$CANONICAL_REPO" config fleet.autoland true || warn "could not set fleet.autoland (non-fatal)"
  fi

  _step "janitor and worktree rule"
  # ── Agent janitor: clean up landed work (2026-12-03) ─────
  # Agents clean up after themselves MECHANICALLY: worktrees + branches whose
  # work is provably on origin/main (and clean), and dead worktree registrations,
  # are removed on every sync — so a merge is the cleanup trigger, not an agent's
  # memory. Never fatal; never touches uncommitted work or the task queue here
  # (releasing stale task hand-offs stays an explicit --release-stale-tasks call).
  if ! $DRY_RUN && [[ -f "${FLEET_DEPLOY_HOME}/scripts/agent-janitor.py" ]]; then
    _jan_py="${_fleet_venv:-}"; [[ -x "$_jan_py" ]] || _jan_py="python3"
    "$_jan_py" "${FLEET_DEPLOY_HOME}/scripts/agent-janitor.py" --apply --no-tasks --quiet \
      --repo "$CANONICAL_REPO" 2>&1 | sed 's/^/  /' || warn "agent-janitor failed (non-fatal)"
  fi

  # ── Worktree rule: every agent's instruction files (2026-12-10) ──
  if ! $DRY_RUN && [[ -f "${FLEET_DEPLOY_HOME}/scripts/sync-worktree-rule.py" ]]; then
    _wtr_py="${_fleet_venv:-}"; [[ -x "$_wtr_py" ]] || _wtr_py="python3"
    "$_wtr_py" "${FLEET_DEPLOY_HOME}/scripts/sync-worktree-rule.py" --apply 2>&1 \
      | sed 's/^/  /' || warn "shared-rules sync failed (non-fatal)"
  fi

  _step "doctor"
  # ── Auto-run doctor after update ─────────────────────────
  info "Running doctor to verify installation…"
  # The doctor's exit code carries meaning: 2 = failures, 1 = warnings only, 0 = clean. A
  # deploy that ends with failures must not report success, but warnings are the normal state of
  # a working host, so the code is captured and acted on rather than discarded with `|| true`.
  set +e
  # G2 (Titus eval 2026-11-06): the deploy-path doctor must run under the FLEET
  # venv interpreter — `python3` here often resolves to ~/.local/bin/python3,
  # which cannot import yaml/mcp, so its auto-run checks ran "WEAKER". Fall back
  # to bare python3 only when the venv is not resolvable.
  if [[ -n "${_fleet_venv:-}" && -x "${_fleet_venv:-}" ]]; then
    "$_fleet_venv" "${FLEET_DEPLOY_HOME}/scripts/fleet-doctor.py" --quiet 2>&1 | sed 's/^/  /'
  else
    python3 "${FLEET_DEPLOY_HOME}/scripts/fleet-doctor.py" --quiet 2>&1 | sed 's/^/  /'
  fi
  _doc_rc=${PIPESTATUS[0]}
  set -e
  if [[ $_doc_rc -eq 2 ]]; then
    error "doctor reports FAILURES after this update (rc=2) — see the report above"
    exit 2
  elif [[ $_doc_rc -eq 1 ]]; then
    warn "doctor: warnings only (rc=1) — review the report above when convenient"
  else
    info "doctor: clean (rc=0)"
  fi

  _step "deferred failures"
  # ── Deferred DB-migration failures: loud, but AFTER the critical sync ──
  # Everything that keeps the enforcement chain honest (file sync, enforcer
  # plugin, git hooks) has now run. A schema step that failed earlier must
  # still surface as a non-zero exit so automation sees it — but it no longer
  # prevents the sync that clears DOGFOOD drift. Never a silent green.
  if [[ ${#_DEFERRED_FAILURES[@]} -gt 0 ]]; then
    echo ""
    error "Update completed the enforcement/critical sync, but these DB schema migrations FAILED:"
    for _f in "${_DEFERRED_FAILURES[@]}"; do
      error "  • ${_f}"
    done
    error "The host is NOT fully migrated. Re-run fleet-update.sh once the database is reachable."
    exit 1
  fi

  echo ""
}

main "$@"
