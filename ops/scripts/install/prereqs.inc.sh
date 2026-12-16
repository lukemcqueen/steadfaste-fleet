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
#     fleet_bash4_candidates       the bash >= 4 candidate list (FLEET_BASH4_CANDIDATES seam)
#     fleet_find_bash4             print the first bash >= 4 found, or fail
#     fleet_ensure_bash4 [--check] find bash >= 4; else offer `brew install bash`
#                                  (tty y/N, or FLEET_ASSUME_YES=1). --check only REPORTS.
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
FLEET_MSG_BASH4="bash >= 4 is required — macOS: brew install bash; Linux: your package manager"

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

fleet_bash4_candidates() {
  fleet_seam FLEET_BASH4_CANDIDATES
}

_fleet_is_bash4() {
  [[ -n "$1" && -x "$1" && ! -d "$1" ]] || return 1
  "$1" -c '[ "${BASH_VERSINFO[0]:-0}" -ge 4 ]' </dev/null >/dev/null 2>&1
}

fleet_find_bash4() {
  local list rest cand
  list="$(fleet_bash4_candidates)"
  rest="$list"
  while [[ -n "$rest" ]]; do
    cand="${rest%%:*}"
    if [[ "$rest" == *:* ]]; then rest="${rest#*:}"; else rest=""; fi
    if _fleet_is_bash4 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  # Linux: the bash on PATH usually IS bash >= 4. Not under a test seam: an explicit
  # candidate list is then the whole answer, so "no bash 4" is testable on Linux too.
  if [[ "$(uname -s 2>/dev/null)" == "Linux" ]] \
     && [[ "$list" == "$(_fleet_seam_default FLEET_BASH4_CANDIDATES)" ]]; then
    cand="$(command -v bash 2>/dev/null || true)"
    if _fleet_is_bash4 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
  fi
  return 1
}

# _fleet_tty_usable <tty> — the tty can be OPENED (read). A detached run (cron,
# curl | bash under nohup, CI) has no controlling terminal and fails here.
_fleet_tty_usable() {
  [[ -n "$1" ]] || return 1
  ( exec 3<"$1" ) 2>/dev/null
}

fleet_ensure_bash4() {
  local check=false brew tty answer=""
  [[ "${1:-}" == "--check" ]] && check=true
  if fleet_find_bash4 >/dev/null; then
    return 0
  fi
  if $check; then
    echo "$FLEET_MSG_BASH4" >&2
    return 1
  fi
  brew="$(fleet_cli brew 2>/dev/null || true)"
  if [[ -z "$brew" ]]; then
    echo "$FLEET_MSG_BASH4" >&2
    echo "  (Homebrew was not found; this installer never installs Homebrew itself)" >&2
    return 1
  fi
  if [[ "${FLEET_ASSUME_YES:-}" == "1" ]]; then
    answer="y"
  else
    tty="$(fleet_seam FLEET_TTY)"
    if _fleet_tty_usable "$tty"; then
      printf 'bash >= 4 is required. Install it now with `brew install bash`? [y/N] ' >>"$tty" 2>/dev/null || true
      IFS= read -r answer <"$tty" || answer=""
    else
      echo "$FLEET_MSG_BASH4" >&2
      echo "  (no terminal to ask on; rerun with FLEET_ASSUME_YES=1 to install it unattended)" >&2
      return 1
    fi
  fi
  case "$answer" in
    y|Y|yes|YES|Yes) ;;
    *)
      echo "$FLEET_MSG_BASH4" >&2
      return 1 ;;
  esac
  echo "Installing bash with Homebrew: ${brew} install bash" >&2
  if ! "$brew" install bash </dev/null; then
    echo "brew install bash FAILED — $FLEET_MSG_BASH4" >&2
    return 1
  fi
  if fleet_find_bash4 >/dev/null; then
    return 0
  fi
  echo "brew install bash finished but no bash >= 4 was found at $(fleet_bash4_candidates)" >&2
  return 1
}

fleet_preflight() {
  local check="" rc=0
  [[ "${1:-}" == "--check" ]] && check="--check"
  if [[ -n "$check" ]]; then
    fleet_check_git || rc=1
    fleet_check_python || rc=1
    fleet_ensure_bash4 --check || rc=1
    return $rc
  fi
  fleet_check_git || return 1
  fleet_check_python || return 1
  fleet_ensure_bash4 || return 1
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    ""|--check) fleet_preflight "$@"; exit $? ;;
    -h|--help) echo "Usage: bash prereqs.inc.sh [--check]"; exit 0 ;;
    *) echo "Usage: bash prereqs.inc.sh [--check]" >&2; exit 2 ;;
  esac
fi
