#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  prereqs.inc.sh — installer preflight (plan H2). Sources paths.inc.sh.
#
#  Every check EXECUTES the tool non-interactively (stdin </dev/null) and treats
#  a failure as "missing": a macOS Command Line Tools shim that exists but cannot
#  run counts as missing, never as present.
#
#     fleet_check_git              git runs
#     fleet_check_python           python3 runs and is >= 3.11
#     fleet_check_bash             current shell is Bash 3.2 or newer
#     fleet_preflight [--check]    all three; the first failure stops the run with
#                                  nothing written. --check reports every check and
#                                  never prompts or runs brew.
#
#  Homebrew itself is NEVER installed. Messages go to stderr.
#  PORTABILITY: bash 3.2.
# ─────────────────────────────────────────────────────────────────────────────

if [[ -z "$(type -t fleet_seam 2>/dev/null)" ]]; then
  # shellcheck source=paths.inc.sh
  . "$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)/paths.inc.sh"
fi

FLEET_MSG_GIT="git is required — macOS: xcode-select --install; Linux: your package manager"

fleet_check_git() {
  if git --version </dev/null >/dev/null 2>&1; then
    return 0
  fi
  echo "$FLEET_MSG_GIT" >&2
  return 1
}

fleet_python_version() {
  # Prints "X.Y" of the python3 on PATH, or nothing when it cannot run.
  python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' </dev/null 2>/dev/null || true
}

fleet_check_python() {
  local found major minor
  found="$(fleet_python_version)"
  major="${found%%.*}"
  minor="${found#*.}"
  if [[ "$found" =~ ^[0-9]+\.[0-9]+$ ]] && { (( major > 3 )) || (( major == 3 && minor >= 11 )); }; then
    return 0
  fi
  echo "python3 >= 3.11 is required (found ${found:-none}) — macOS: brew install python@3.12" >&2
  return 1
}

fleet_check_bash() {
  if (( BASH_VERSINFO[0] > 3 || (BASH_VERSINFO[0] == 3 && BASH_VERSINFO[1] >= 2) )); then
    return 0
  fi
  echo "Bash 3.2 or newer is required (found ${BASH_VERSION})." >&2
  return 1
}

fleet_preflight() {
  local check="" rc=0
  [[ "${1:-}" == "--check" ]] && check="--check"
  if [[ -n "$check" ]]; then
    fleet_check_git || rc=1
    fleet_check_python || rc=1
    fleet_check_bash || rc=1
    return $rc
  fi
  fleet_check_git || return 1
  fleet_check_python || return 1
  fleet_check_bash || return 1
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    ""|--check) fleet_preflight "$@"; exit $? ;;
    -h|--help) echo "Usage: bash prereqs.inc.sh [--check]"; exit 0 ;;
    *) echo "Usage: bash prereqs.inc.sh [--check]" >&2; exit 2 ;;
  esac
fi
