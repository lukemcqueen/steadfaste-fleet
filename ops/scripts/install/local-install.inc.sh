#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  local-install.inc.sh — the LOCAL install path (plan I2), shared by
#  ops/install/install.sh (with its host stack, I3) and ops/install/quick-start.sh
#  (without it, I4). Sourced, never executed. The caller sets REPO_ROOT to the
#  canonicalised script-relative root (`cd -P "$(dirname "$0")/../.." && pwd`).
#
#     fleet_install_root_check     REPO_ROOT is a steadfaste-fleet git clone (no writes)
#     fleet_local_install [<host-stack-fn>]
#         preflight → root check → FLEET_REPO=REPO_ROOT → record (--write=force)
#         → agent identity (os-config.sh) → deploy (fleet-update.sh --no-wire)
#         → [host stack] → `fleet install` → `fleet doctor`
#
#  Failure semantics: preflight / root check / record → stop, nothing (further)
#  written. A DEPLOY failure skips the host stack and `fleet install` (nothing is
#  wired against a partial deploy dir); the doctor still runs. Any later step's
#  failure is captured, the remaining steps run, the summary names it, and the
#  return status is non-zero. Every child runs with stdin </dev/null.
#
#  PORTABILITY: bash 3.2 (macOS /bin/bash).
# ─────────────────────────────────────────────────────────────────────────────

# shellcheck source=prereqs.inc.sh
. "${REPO_ROOT}/ops/scripts/install/prereqs.inc.sh"

FLEET_ZIP_MSG="this is not a git clone — install with: git clone https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet (a ZIP download is not supported)"

_fli_info() { printf '\033[0;32m✓\033[0m %s\n' "$*"; }
_fli_err()  { printf '\033[0;31m✗\033[0m %s\n' "$*" >&2; }
_fli_head() { printf '\n\033[0;36m\033[1m━━━ %s ━━━\033[0m\n' "$*"; }

FLEET_INSTALL_FAILED=""
_fli_failed() {
  FLEET_INSTALL_FAILED="${FLEET_INSTALL_FAILED}${FLEET_INSTALL_FAILED:+, }$1"
}

fleet_install_root_check() {
  if [[ -z "${REPO_ROOT:-}" || ! -e "${REPO_ROOT}/.git" ]]; then
    _fli_err "${REPO_ROOT:-<unknown>}: ${FLEET_ZIP_MSG}"
    return 1
  fi
  if ! fleet_is_source_root "$REPO_ROOT"; then
    _fli_err "${REPO_ROOT} is not a usable steadfaste-fleet clone (needs AGENTS.md, ops/scripts/fleet-update.sh and .git, outside the deploy dir $(fleet_deploy_dir))"
    return 1
  fi
  return 0
}

# The fleet CLI of THIS clone (its launcher runs its own fleet.py).
_fli_fleet() {
  bash "${REPO_ROOT}/ops/scripts/fleet/bin/fleet" "$@" </dev/null
}

fleet_local_install() {
  local host_stack="${1:-}" rc=0 deploy_ok=true
  _fli_head "Preflight"
  fleet_preflight || return 1
  fleet_install_root_check || return 1
  _fli_info "source: ${REPO_ROOT}"

  # Install is the one command that re-records the source dir (both files).
  FLEET_REPO="$REPO_ROOT"
  export FLEET_REPO
  unset REPO_DIR
  if ! fleet_resolve_source_dir cli --write=force >/dev/null; then
    _fli_err "could not record the source dir in $(fleet_deploy_dir)/state"
    return 1
  fi
  _fli_info "recorded source dir: $(fleet_deploy_dir)/state/source-dir"

  # Identity: the SAME os-config.sh routine install.sh always used (FU-2 owns changes).
  # shellcheck source=os-config.sh
  . "${REPO_ROOT}/ops/scripts/install/os-config.sh"
  if ! ensure_agent_identity; then
    printf '\033[1;33m⚠\033[0m %s\n' "agent identity not provisioned — the deploy will refuse until AGENT_NAME is set" >&2
  fi

  _fli_head "Deploy (fleet-update.sh --no-wire)"
  rc=0
  bash "${REPO_ROOT}/ops/scripts/fleet-update.sh" --no-wire </dev/null || rc=$?
  if [[ $rc -ne 0 ]]; then
    _fli_err "deploy FAILED (fleet-update.sh --no-wire, rc=${rc}) — the host stack and harness wiring were skipped"
    _fli_failed "deploy (fleet-update.sh --no-wire, rc=${rc})"
    deploy_ok=false
  fi

  if $deploy_ok && [[ -n "$host_stack" ]]; then
    _fli_head "Host stack"
    rc=0
    set +e
    ( set -e; "$host_stack" ) </dev/null
    rc=$?
    set -e
    if [[ $rc -ne 0 ]]; then
      _fli_err "host stack FAILED (rc=${rc})"
      _fli_failed "host stack (rc=${rc})"
    fi
  fi

  if $deploy_ok; then
    _fli_head "Wire harnesses (fleet install)"
    rc=0
    _fli_fleet install || rc=$?
    if [[ $rc -ne 0 ]]; then
      _fli_failed "fleet install (rc=${rc})"
    fi
  fi

  _fli_head "Doctor (fleet doctor)"
  rc=0
  _fli_fleet doctor --quiet || rc=$?
  if [[ $rc -ge 2 ]]; then
    _fli_failed "fleet doctor (rc=${rc}: FAIL)"
  elif [[ $rc -eq 1 ]]; then
    _fli_info "the doctor reported warnings (rc=1) — review them above"
  fi

  _fli_head "Summary"
  if [[ -n "$FLEET_INSTALL_FAILED" ]]; then
    _fli_err "install finished with failures: ${FLEET_INSTALL_FAILED}"
    return 1
  fi
  _fli_info "install complete — source ${REPO_ROOT}, deploy $(fleet_deploy_dir)"
  return 0
}
