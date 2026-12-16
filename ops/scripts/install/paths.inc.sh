#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  paths.inc.sh — the ONE implementation of fleet path resolution (plan H1).
#
#  Sourced by fleet-update.sh, prereqs.inc.sh, repo-scan.inc.sh and the
#  installers; executed directly by Python callers (fleet.py, the doctor):
#
#     bash paths.inc.sh resolve <update|cli|uninstall|doctor> [--write|--write=force]
#     bash paths.inc.sh seam <NAME>
#     bash paths.inc.sh cli <name>          (fleet_cli: an invocable path, or exit 1)
#     bash paths.inc.sh has-hermes          (fleet_has_hermes: exit 0/1)
#     bash paths.inc.sh optout-marker <h>   (fleet_harness_optout_marker)
#     bash paths.inc.sh deploy-dir          (fleet_deploy_dir)
#     bash paths.inc.sh allowed <h>         (fleet_harness_allowed: exit 0/1)
#
#  Functions:
#     fleet_deploy_dir             the deploy dir (${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet})
#     fleet_abs <path>             absolute, no `.`/`..` component, canonicalised write-free
#     fleet_path_inside <c> <p>    c == p, or c is a descendant of p (both canonical)
#     fleet_is_source_root <dir>   AGENTS.md + ops/scripts/fleet-update.sh + `.git` (-e),
#                                  and neither inside-direction with the deploy dir
#     fleet_resolve_source_dir <mode> [--write|--write=force]
#     fleet_has_hermes             hermes on PATH, the deploy-dir venv binary, or ~/.hermes/config.yaml
#     fleet_cli <name>             an invocable absolute path, or fail
#     fleet_seam <NAME>            a test seam's value — honoured only when FLEET_TEST=1
#     fleet_fail_at <point>        FLEET_TEST_FAIL_AT simulation point (fails when it matches)
#     fleet_harness_allowed <h>    harness_allowed(h) via `harness.py allowed` (exit 0/1)
#
#  PORTABILITY: bash 3.2 (macOS /bin/bash). No associative arrays, no mapfile,
#  no ${v,,}, no readlink -f. Sourcing changes no shell option; every function
#  is safe under the caller's `set -euo pipefail`.
# ─────────────────────────────────────────────────────────────────────────────

# Where this file lives — the anchor of the script-relative walk-up.
_FLEET_PATHS_HERE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

FLEET_SOURCE_DIR_FIX="rerun ops/install/install.sh (or quick-start.sh) from your clone, or fix or remove"

fleet_deploy_dir() {
  printf '%s' "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}"
}

# ── Test seams ───────────────────────────────────────────────────────────────
# The ONLY reader of these variables (a grep test enforces it). Outside a test
# run (FLEET_TEST=1) a set seam is ignored with a warning and the default wins,
# so a stray export can never redirect a real install.
_fleet_seam_default() {
  case "$1" in
    FLEET_TEST_FAIL_AT)     printf '%s' "" ;;
    FLEET_BASH4_CANDIDATES) printf '%s' "/opt/homebrew/bin/bash:/usr/local/bin/bash:/opt/local/bin/bash" ;;
    FLEET_TTY)              printf '%s' "/dev/tty" ;;
    FLEET_SCAN_ROOTS)       printf '%s' "/home:/opt:/srv:/var/www:/var/repo:/Users" ;;
    FLEET_TEST_CLONE_URL)   printf '%s' "https://github.com/lukemcqueen/steadfaste-fleet.git" ;;
    *) return 1 ;;
  esac
}

fleet_seam() {
  local name="${1:-}" def val
  if ! def="$(_fleet_seam_default "$name")"; then
    echo "fleet_seam: unknown seam '${name}'" >&2
    return 2
  fi
  val="${!name:-}"
  if [[ -n "$val" ]]; then
    if [[ "${FLEET_TEST:-}" == "1" ]]; then
      printf '%s\n' "$val"
      return 0
    fi
    echo "warning: ignoring ${name} (FLEET_TEST is not 1)" >&2
  fi
  printf '%s\n' "$def"
}

# fleet_fail_at <point> — returns 1 (with a line on stderr) when the
# FLEET_TEST_FAIL_AT seam names this point; 0 otherwise.
fleet_fail_at() {
  local want
  want="$(fleet_seam FLEET_TEST_FAIL_AT)"
  if [[ -n "$want" && "$want" == "$1" ]]; then
    echo "FLEET_TEST_FAIL_AT=$1: simulated failure" >&2
    return 1
  fi
  return 0
}

# ── Paths ────────────────────────────────────────────────────────────────────
# fleet_abs <path> — prints the canonical absolute path. Rejects a relative path
# or one with a `.`/`..` component. Write-free: the nearest EXISTING ancestor is
# resolved with `cd -P` and the not-yet-existing rest is appended, so a fresh
# HOME canonicalises without creating anything.
fleet_abs() {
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
  # Strip trailing slashes (keep a lone /).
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

# fleet_path_inside <c> <p> — true iff canonical c == canonical p or c is a
# descendant of p.
fleet_path_inside() {
  local c p
  c="$(fleet_abs "${1:-}" 2>/dev/null)" || return 1
  p="$(fleet_abs "${2:-}" 2>/dev/null)" || return 1
  [[ "$c" == "$p" ]] && return 0
  [[ "$p" == "/" ]] && return 0
  [[ "$c" == "$p"/* ]]
}

# fleet_is_source_root <dir> — a steadfaste-fleet git clone (a worktree's `.git`
# is a FILE, a clone's a dir: tested with -e) that is neither inside the deploy
# dir nor contains it.
fleet_is_source_root() {
  local d deploy
  d="$(fleet_abs "${1:-}" 2>/dev/null)" || return 1
  [[ -f "$d/AGENTS.md" && -f "$d/ops/scripts/fleet-update.sh" && -e "$d/.git" ]] || return 1
  deploy="$(fleet_deploy_dir)"
  if fleet_path_inside "$d" "$deploy" || fleet_path_inside "$deploy" "$d"; then
    return 1
  fi
  return 0
}

# Atomic write: tmp file in the same dir + rename.
_fleet_write_atomic() {
  local dest="$1" value="$2" tmp
  mkdir -p "$(dirname "$dest")" || return 1
  tmp="${dest}.tmp.$$"
  printf '%s\n' "$value" >"$tmp" || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$dest" || { rm -f "$tmp"; return 1; }
}

_fleet_read_record() {
  # First line of a record file, surrounding whitespace stripped.
  local v=""
  IFS= read -r v <"$1" || true
  v="${v#"${v%%[![:space:]]*}"}"
  v="${v%"${v##*[![:space:]]}"}"
  printf '%s' "$v"
}

# fleet_resolve_source_dir <mode> [--write|--write=force]
#   mode: update | cli | uninstall | doctor
#   Order: $FLEET_REPO → [update: $REPO_DIR, ignored with a warning if invalid]
#          → <deploy>/state/source-dir → script-relative walk-up (stops at $HOME
#          or /; a hit inside the deploy dir is skipped) → $HOME/steadfaste-fleet
#          → $HOME/git/steadfaste-fleet.
#   A RECORDED candidate ($FLEET_REPO, a present state/source-dir) is judged on
#   FIRST HIT: only the first one reached decides. Failing the marker test is
#     update/cli → exit status 1, naming it and the fix;
#     uninstall  → "not found" (status 2);
#     doctor     → reported on stdout as "INVALID<TAB><kind><TAB><path>" (status 3).
#   Not found anywhere → status 2. Success prints the dir and returns 0.
#   --write        writes state/source-dir when absent, and state/source-dir.install
#                  whenever that file alone is absent — the baseline copies the
#                  RECORD's value (atomic tmp + rename).
#   --write=force  overwrites both with the resolved value (install only).
fleet_resolve_source_dir() {
  local mode="${1:-}" write="${2:-}" deploy rec base cand kind="" val=""
  case "$mode" in update|cli|uninstall|doctor) ;; *)
    echo "fleet_resolve_source_dir: mode must be update|cli|uninstall|doctor (got '${mode}')" >&2
    return 2 ;;
  esac
  case "$write" in ""|--write|--write=force) ;; *)
    echo "fleet_resolve_source_dir: unknown option '${write}'" >&2
    return 2 ;;
  esac
  deploy="$(fleet_deploy_dir)"
  rec="${deploy}/state/source-dir"
  base="${deploy}/state/source-dir.install"

  if [[ -n "${FLEET_REPO:-}" ]]; then
    kind="FLEET_REPO"; val="$FLEET_REPO"
  else
    if [[ "$mode" == "update" && -n "${REPO_DIR:-}" ]]; then
      if fleet_is_source_root "$REPO_DIR"; then
        val="$(fleet_abs "$REPO_DIR")"
      else
        echo "warning: ignoring REPO_DIR=${REPO_DIR}: not a steadfaste-fleet clone" >&2
      fi
    fi
    if [[ -z "$val" && -f "$rec" ]]; then
      kind="state/source-dir"; val="$(_fleet_read_record "$rec")"
    fi
  fi

  if [[ -n "$kind" ]]; then
    # A recorded candidate: judged on first hit.
    if ! fleet_is_source_root "$val"; then
      case "$mode" in
        update|cli)
          if [[ "$kind" == "FLEET_REPO" ]]; then
            echo "ERROR: FLEET_REPO=${val} is not a steadfaste-fleet clone (needs AGENTS.md, ops/scripts/fleet-update.sh and .git, outside ${deploy})." >&2
            echo "  Fix: unset FLEET_REPO, or ${FLEET_SOURCE_DIR_FIX} ${rec}" >&2
          else
            echo "ERROR: the recorded source dir '${val}' (${rec}) is not a steadfaste-fleet clone." >&2
            echo "  Fix: ${FLEET_SOURCE_DIR_FIX} ${rec}" >&2
          fi
          return 1 ;;
        uninstall)
          echo "source dir not found (${kind}=${val} is not a steadfaste-fleet clone)" >&2
          return 2 ;;
        doctor)
          printf 'INVALID\t%s\t%s\n' "$kind" "$val"
          return 3 ;;
      esac
    fi
    val="$(fleet_abs "$val")"
  fi

  if [[ -z "$val" ]]; then
    # Script-relative walk-up from this file's own location.
    local home_c here
    home_c="$(fleet_abs "$HOME" 2>/dev/null || printf '%s' "$HOME")"
    here="$_FLEET_PATHS_HERE"
    while [[ -n "$here" && "$here" != "/" && "$here" != "$home_c" ]]; do
      if fleet_is_source_root "$here"; then
        val="$here"; break
      fi
      here="${here%/*}"
      [[ -z "$here" ]] && here="/"
    done
  fi
  if [[ -z "$val" ]]; then
    for cand in "${HOME}/steadfaste-fleet" "${HOME}/git/steadfaste-fleet"; do
      if fleet_is_source_root "$cand"; then
        val="$(fleet_abs "$cand")"; break
      fi
    done
  fi
  if [[ -z "$val" ]]; then
    echo "source dir not found: no steadfaste-fleet clone at \$FLEET_REPO, ${rec}, above ${_FLEET_PATHS_HERE}, ~/steadfaste-fleet or ~/git/steadfaste-fleet" >&2
    return 2
  fi

  case "$write" in
    --write=force)
      _fleet_write_atomic "$rec" "$val" || return 1
      _fleet_write_atomic "$base" "$val" || return 1 ;;
    --write)
      if [[ ! -f "$rec" ]]; then
        _fleet_write_atomic "$rec" "$val" || return 1
      fi
      if [[ ! -f "$base" ]]; then
        _fleet_write_atomic "$base" "$(_fleet_read_record "$rec")" || return 1
      fi ;;
  esac
  printf '%s\n' "$val"
}

# ── Harness presence / CLIs ──────────────────────────────────────────────────
fleet_has_hermes() {
  command -v hermes >/dev/null 2>&1 && return 0
  [[ -x "$(fleet_deploy_dir)/hermes-agent/venv/bin/hermes" ]] && return 0
  [[ -f "${HOME}/.hermes/config.yaml" ]]
}

# fleet_cli <name> — print an invocable absolute path for a CLI, or fail. PATH
# first, then the per-user install dirs, then the harness's own install
# location, then MCP_CLI_FALLBACK_DIRS (colon-separated; default the Homebrew
# dirs, which a non-interactive macOS shell often lacks; set it EMPTY to search
# PATH and $HOME only — the same knob mcp-surface.inc.sh's resolve_cli honours).
fleet_cli() {
  local name="${1:-}" cand found=""
  [[ -n "$name" && "$name" != */* ]] || return 1
  found="$(command -v "$name" 2>/dev/null || true)"
  if [[ "$found" == /* && -x "$found" && ! -d "$found" ]]; then
    printf '%s\n' "$found"
    return 0
  fi
  while IFS= read -r cand; do
    if [[ -n "$cand" && -x "$cand" && ! -d "$cand" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done <<EOF_CANDS
$(_fleet_cli_candidates "$name")
EOF_CANDS
  return 1
}

_fleet_cli_candidates() {
  local name="$1" fallback rest dir
  printf '%s\n' "${HOME}/.local/bin/${name}" "${HOME}/bin/${name}"
  case "$name" in
    hermes)   printf '%s\n' "$(fleet_deploy_dir)/hermes-agent/venv/bin/hermes" \
                             "${HOME}/.hermes/hermes-agent/venv/bin/hermes" ;;
    pi)       printf '%s\n' "${HOME}/.pi/agent/bin/pi" ;;
    opencode) printf '%s\n' "${HOME}/.opencode/bin/opencode" ;;
  esac
  fallback="${MCP_CLI_FALLBACK_DIRS-/opt/homebrew/bin:/usr/local/bin}"
  rest="$fallback"
  while [[ -n "$rest" ]]; do
    dir="${rest%%:*}"
    if [[ "$rest" == *:* ]]; then rest="${rest#*:}"; else rest=""; fi
    [[ -n "$dir" ]] && printf '%s\n' "${dir}/${name}"
  done
  return 0
}

# fleet_harness_allowed <h> — harness_allowed(h) through `harness.py allowed`
# (registry presence AND no opt-out marker); exit 0 allowed, 1 not. The verdict
# has ONE implementation (harness.py). It is believed only when the run PROVES
# it: rc 0 with stdout "<h>: allowed …", rc 1 with "<h>: not allowed …", or rc 2
# with "unknown harness" on stderr (a name the registry lacks is not allowed).
# Anything else — harness.py or an interpreter that imports yaml not found, a
# stale deployed harness.py without `allowed` (argparse: rc 2, "invalid
# choice"), a crash, the COULD-NOT-VERIFY exit 3 — is "cannot evaluate", and
# only then does this fall back to "no opt-out marker" with a warning naming the
# reason. A bare python3 is used only once it is shown to import yaml.
fleet_harness_allowed() {
  local h="${1:-}" hp="" py="" lib="" cand rc="" out="" err="" reason="" deploy
  [[ -n "$h" ]] || return 1
  deploy="$(fleet_deploy_dir)"
  for cand in "${_FLEET_PATHS_HERE}/../fleet/harness.py" \
              "${_FLEET_PATHS_HERE}/fleet-harness.py" \
              "${_FLEET_PATHS_HERE}/../fleet-harness.py" \
              "${deploy}/scripts/fleet-harness.py"; do
    if [[ -f "$cand" ]]; then hp="$cand"; break; fi
  done
  for cand in "${_FLEET_PATHS_HERE}/../lib/python-with-module.sh" \
              "${_FLEET_PATHS_HERE}/lib/python-with-module.sh" \
              "${deploy}/scripts/lib/python-with-module.sh"; do
    if [[ -f "$cand" ]]; then lib="$cand"; break; fi
  done
  [[ -n "$lib" ]] && py="$(bash "$lib" --print yaml 2>/dev/null || true)"
  if [[ -z "$py" ]]; then
    cand="$(command -v python3 2>/dev/null || true)"
    if [[ -n "$cand" ]] && env -u PYTHONPATH -u PYTHONHOME "$cand" -c 'import yaml' >/dev/null 2>&1 </dev/null; then
      py="$cand"
    fi
  fi
  if [[ -z "$hp" ]]; then
    reason="harness.py not found"
  elif [[ -z "$py" ]]; then
    reason="no python3 that imports yaml"
  else
    err="$(mktemp "${TMPDIR:-/tmp}/fleet-allowed.XXXXXX" 2>/dev/null || true)"
    rc=0
    out="$("$py" "$hp" allowed "$h" 2>"${err:-/dev/null}" </dev/null)" || rc=$?
    case "$rc" in
      0) if [[ "$out" == "${h}: allowed"* ]]; then [[ -n "$err" ]] && rm -f "$err"; return 0; fi ;;
      1) if [[ "$out" == "${h}: not allowed"* ]]; then [[ -n "$err" ]] && rm -f "$err"; return 1; fi ;;
      2) if [[ -n "$err" ]] && grep -q "unknown harness" "$err" 2>/dev/null; then rm -f "$err"; return 1; fi ;;
    esac
    reason="harness.py allowed exited ${rc} without a verdict"
    [[ -n "$err" ]] && rm -f "$err"
  fi
  echo "warning: cannot evaluate harness_allowed(${h}) (${reason}); using the opt-out marker only" >&2
  [[ ! -e "${deploy}/state/harness-optout/${h}" ]]
}

# fleet_harness_optout_marker <h> — the opt-out marker path.
fleet_harness_optout_marker() {
  printf '%s/state/harness-optout/%s\n' "$(fleet_deploy_dir)" "${1:-}"
}

# ── Direct execution (not when sourced) ──────────────────────────────────────
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    resolve) shift; fleet_resolve_source_dir "$@"; exit $? ;;
    seam)    shift; fleet_seam "$@"; exit $? ;;
    cli)     shift; fleet_cli "${1:-}"; exit $? ;;
    has-hermes) fleet_has_hermes; exit $? ;;
    optout-marker)
      shift
      if [[ ! "${1:-}" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
        echo "optout-marker: invalid harness name '${1:-}'" >&2; exit 2
      fi
      fleet_harness_optout_marker "$1"; exit 0 ;;
    deploy-dir) fleet_deploy_dir; echo; exit 0 ;;
    allowed) shift; fleet_harness_allowed "${1:-}"; exit $? ;;
    -h|--help)
      echo "Usage: bash paths.inc.sh resolve <update|cli|uninstall|doctor> [--write|--write=force]"
      echo "       bash paths.inc.sh seam <NAME> | cli <name> | has-hermes | optout-marker <h> | deploy-dir | allowed <h>"
      exit 0 ;;
    *)
      echo "Usage: bash paths.inc.sh resolve <update|cli|uninstall|doctor> [--write|--write=force]" >&2
      echo "       bash paths.inc.sh seam <NAME> | cli <name> | has-hermes | optout-marker <h> | deploy-dir | allowed <h>" >&2
      exit 2 ;;
  esac
fi
