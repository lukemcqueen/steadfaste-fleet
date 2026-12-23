#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  uninstall.sh — remove the fleet's wiring from this host (plan X1–X7).
#  `fleet uninstall …` delegates here as-is (it resolves nothing itself).
#
#  Usage:
#    uninstall.sh <harness>…        unwire the named harnesses and opt them out
#                                   (the next update / `fleet install` skips them)
#    uninstall.sh                   unwire every harness, remove the git hooks + per-repo
#                                   pins, the Hermes crons and the daily update job
#    uninstall.sh --all             … and the fleet's own services (exact unit names)
#    uninstall.sh --all --purge     … and delete the deploy dir LAST (guarded; typed
#                                   confirmation on the terminal, or --yes)
#    --dry-run                      print every action, change nothing
#    --yes                          confirm --purge without a prompt (FLEET_ASSUME_YES
#                                   never does)
#
#  The matrix (X1):
#    mode           harness entries  opt-out  hooks+pins  Hermes crons      update job  units    deploy dir
#    <h>…           named            written  kept        iff hermes named  kept        kept     kept
#    (no flag)      all              none     removed     if on disk        removed     kept     kept
#    --all          all              none     removed     if on disk        removed     removed  kept
#    --all --purge  all              —        removed     if on disk        removed     removed  deleted LAST
#
#  Reconnecting: after a no-flag or --all uninstall nothing automated re-creates
#  anything. ANY `fleet install` form reconnects the HOST — it restores the update
#  job, so the next update wires every harness harness_allowed() accepts (not only
#  a named one) and re-adds the Hermes crons when Hermes is allowed and invocable.
#  To keep a harness out, `fleet uninstall <h>` (writes its opt-out).
#
#  The source dir (your clone) is never deleted; only fleet-header hook files and a
#  local core.hooksPath equal to the repo's own hooks dir are removed from repos.
#  PORTABILITY: bash 3.2.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

_UN_HERE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _un_inc in paths.inc.sh repo-scan.inc.sh; do
  if [[ -f "${_UN_HERE}/${_un_inc}" ]]; then
    # shellcheck disable=SC1090
    . "${_UN_HERE}/${_un_inc}"
  elif [[ -f "${_UN_HERE}/install/${_un_inc}" ]]; then
    # shellcheck disable=SC1090
    . "${_UN_HERE}/install/${_un_inc}"
  else
    echo "uninstall.sh: helper missing: ${_un_inc} (looked in ${_UN_HERE})" >&2
    exit 1
  fi
done

_un_usage() {
  cat <<'USAGE'
Usage: uninstall.sh [<harness>…] [--dry-run]
       uninstall.sh [--all [--purge [--yes]]] [--dry-run]
  <harness>…      unwire the named harnesses and write their opt-out
  (no argument)   unwire every harness; remove git hooks + pins, Hermes crons, update job
  --all           also remove the fleet's own services (exact unit names)
  --purge         with --all: delete the deploy dir LAST (typed confirmation or --yes)
  --dry-run       print every action, change nothing
Reconnect with `fleet install` (any form restores the update job).
USAGE
}

UN_DRY=false
UN_ALL=false
UN_PURGE=false
UN_YES=false
UN_NAMES=""

_un_parse() {
  local a
  for a in "$@"; do
    case "$a" in
      --dry-run) UN_DRY=true ;;
      --all)     UN_ALL=true ;;
      --purge)   UN_PURGE=true ;;
      --yes)     UN_YES=true ;;
      -h|--help) _un_usage; exit 0 ;;
      -*)        echo "uninstall.sh: unknown option: ${a}" >&2; _un_usage >&2; exit 2 ;;
      *)
        if [[ ! "$a" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
          echo "uninstall.sh: invalid harness name: ${a}" >&2; exit 2
        fi
        UN_NAMES="${UN_NAMES}${UN_NAMES:+ }${a}" ;;
    esac
  done
  if $UN_PURGE && ! $UN_ALL; then
    echo "uninstall.sh: --purge requires --all" >&2; _un_usage >&2; exit 2
  fi
  if [[ -n "$UN_NAMES" ]] && $UN_ALL; then
    echo "uninstall.sh: name harnesses OR pass --all, not both" >&2; _un_usage >&2; exit 2
  fi
}

_un_say()  { printf '%s\n' "$*"; }
_un_warn() { printf '\033[1;33m⚠\033[0m %s\n' "$*" >&2; }

# _un_do <description> <cmd…> — run, or print under --dry-run. A failing step is
# reported and counted; the rest of the uninstall still runs.
UN_FAILED=0
_un_do() {
  local what="$1"; shift
  if $UN_DRY; then
    _un_say "would: ${what}"
    return 0
  fi
  _un_say "→ ${what}"
  if ! "$@"; then
    _un_warn "FAILED: ${what}"
    UN_FAILED=$((UN_FAILED + 1))
  fi
  return 0
}

# A script beside this one (source: ops/scripts/install/, plus ops/scripts/ for
# install-crons.sh; deployed: scripts/ flat).
_un_script() {
  local n="$1" c
  for c in "${_UN_HERE}/${n}" "${_UN_HERE}/../${n}" "$(fleet_deploy_dir)/scripts/${n}"; do
    if [[ -f "$c" ]]; then printf '%s\n' "$c"; return 0; fi
  done
  return 1
}

_un_harness_py() {
  local c
  for c in "${_UN_HERE}/../fleet/harness.py" "${_UN_HERE}/fleet-harness.py" \
           "${_UN_HERE}/../fleet-harness.py" "$(fleet_deploy_dir)/scripts/fleet-harness.py"; do
    if [[ -f "$c" ]]; then printf '%s\n' "$c"; return 0; fi
  done
  return 1
}

# Lines "name<TAB>script script…" for every registry harness (from `harness.py wiring`).
_un_wiring() {
  local hp lib="" py=""
  hp="$(_un_harness_py)" || { echo "uninstall.sh: harness.py not found" >&2; return 1; }
  for lib in "${_UN_HERE}/../lib/python-with-module.sh" "${_UN_HERE}/lib/python-with-module.sh" \
             "$(fleet_deploy_dir)/scripts/lib/python-with-module.sh"; do
    [[ -f "$lib" ]] && break
  done
  [[ -f "$lib" ]] && py="$(bash "$lib" --print yaml 2>/dev/null || true)"
  [[ -n "$py" ]] || py="$(command -v python3 2>/dev/null || true)"
  [[ -n "$py" ]] || { echo "uninstall.sh: no python3 to read the harness registry" >&2; return 1; }
  # The same tolerant parse fleet.py's _wiring uses: anything before the first
  # "{" (a resolver's banner) is skipped, so install and uninstall accept the
  # same `harness.py wiring` output.
  "$py" "$hp" wiring </dev/null | "$py" -c '
import json, sys
out = sys.stdin.read()
data, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
for h in data["harnesses"]:
    print(h["name"] + "\t" + " ".join(h["register"]))
'
}

# ── X2: harness file/CLI entries ─────────────────────────────────────────────
# The registry names each register script by its path relative to the source
# dir (as `fleet install` runs it). Resolve that path first — exactly the script
# install ran — and fall back to the deploy dir's flat copy (by basename) only
# when there is no source dir. A test pins register basenames unique, so the
# fallback cannot pick another harness's script.
# _UN_SRC is resolved once in un_main ("" when there is no source dir).
_UN_SRC=""
_un_register_script() {
  local rel="$1"
  if [[ -n "$_UN_SRC" && -f "${_UN_SRC}/${rel}" ]]; then
    printf '%s\n' "${_UN_SRC}/${rel}"; return 0
  fi
  _un_script "${rel##*/}"
}

_un_remove_harness() {
  local name="$1" scripts="$2" rel base s
  for rel in $scripts; do
    base="${rel##*/}"
    if s="$(_un_register_script "$rel")"; then
      _un_do "${name}: ${base} --remove" bash "$s" --remove
    else
      _un_warn "${name}: ${base} not found — its entries were not removed"
      UN_FAILED=$((UN_FAILED + 1))
    fi
  done
}

_un_write_optout() {
  local m
  m="$(fleet_harness_optout_marker "$1")"
  mkdir -p "$(dirname "$m")" && printf 'opted out by fleet uninstall %s\n' "$1" >"$m"
}

# ── Hermes crons (X1/X3) ─────────────────────────────────────────────────────
_un_hermes_crons() {
  local s
  s="$(_un_script install-crons.sh)" || { _un_warn "install-crons.sh not found — Hermes crons kept"; return 0; }
  _un_do "Hermes crons: install-crons.sh --uninstall" bash "$s" --uninstall
}

# ── X4: git hooks ────────────────────────────────────────────────────────────
# A fleet hook copy: its exact header line (repo-scan.inc.sh fleet_is_fleet_hook) —
# never a phrase match, so a user's own hook is never deleted.
_un_is_fleet_hook() {
  fleet_is_fleet_hook "$1"
}

_un_global_hooks() {
  local fleet_hooks cur
  fleet_hooks="$(fleet_deploy_dir)/hooks"
  cur="$(git config --global core.hooksPath 2>/dev/null || true)"
  if [[ -n "$cur" ]]; then
    cur="${cur/#\~/$HOME}"
    if [[ "$cur" == "$fleet_hooks" ]] || \
       { [[ "$cur" == /* ]] && fleet_path_inside "$cur" "$fleet_hooks" && fleet_path_inside "$fleet_hooks" "$cur"; }; then
      _un_do "git: unset global core.hooksPath (${cur})" git config --global --unset core.hooksPath
    else
      _un_say "git: global core.hooksPath ${cur} is not the fleet's (${fleet_hooks}) — kept"
    fi
  fi
}

_un_repo_hooks() {
  local repo="$1" hooks f local_hp global_hp
  [[ -d "$repo" ]] || return 0
  hooks="$(fleet_repo_hooks_dir "$repo" 2>/dev/null)" || return 0
  for f in pre-commit pre-push post-commit post-push prepare-commit-msg; do
    if _un_is_fleet_hook "${hooks}/${f}"; then
      _un_do "${repo}: remove fleet hook ${f}" rm -f "${hooks}/${f}"
    fi
  done
  if [[ "$(git -C "$repo" config --local core.sshCommand 2>/dev/null || true)" == "$FLEET_PUSH_SSH_COMMAND" ]]; then
    _un_do "${repo}: unset local core.sshCommand" git -C "$repo" config --local --unset core.sshCommand
  fi
  local_hp="$(git -C "$repo" config --local core.hooksPath 2>/dev/null || true)"
  if [[ -n "$local_hp" && "$local_hp" == "$hooks" ]]; then
    global_hp="$(git config --global core.hooksPath 2>/dev/null || true)"
    if $UN_DRY && [[ "$global_hp" == "$(fleet_deploy_dir)/hooks" ]]; then
      global_hp=""   # the dry run would have unset it above
    fi
    if [[ -z "$global_hp" ]]; then
      _un_do "${repo}: unset local core.hooksPath" git -C "$repo" config --local --unset core.hooksPath
    fi
  fi
}

_un_git_hooks() {
  local s tmp repo src
  _un_global_hooks
  if s="$(_un_script install-score-hook.sh)"; then
    _un_do "git: install-score-hook.sh --remove" bash "$s" --remove
  fi
  # A scan failure is a counted step failure, never an abort: the summary still
  # prints and the temp file is cleaned up.
  if ! tmp="$(mktemp "${TMPDIR:-/tmp}/fleet-unscan.XXXXXX")"; then
    _un_warn "FAILED: git: cannot create a temp file for the repo scan — per-repo hooks not checked"
    UN_FAILED=$((UN_FAILED + 1))
  elif ! fleet_scan_repos >"$tmp"; then
    rm -f "$tmp"
    _un_warn "FAILED: git: the repo scan failed — per-repo hooks not checked"
    UN_FAILED=$((UN_FAILED + 1))
  else
    while IFS= read -r -d '' repo; do
      fleet_repo_owned_by_me "$repo" || continue
      _un_repo_hooks "$repo"
    done <"$tmp"
    rm -f "$tmp"
  fi
  src="$_UN_SRC"
  for repo in "$src" "${HOME}/steadfaste-fleet" "${HOME}/git/steadfaste-fleet"; do
    [[ -n "$repo" && -e "${repo}/.git" ]] && _un_repo_hooks "$repo"
  done
  _un_say "git: scanned $(fleet_scan_roots | tr ':' ' ') (repos owned by $(id -un))"
  _un_say "  for a repo outside those roots run: git -C <repo> config --local --unset core.hooksPath"
  _un_say "  and delete the fleet hook files (pre-commit-score, pre-push-pull, post-commit-audit,"
  _un_say "  post-push-audit, prepare-commit-msg-session copies) from its hooks dir"
}

# ── update job ───────────────────────────────────────────────────────────────
_un_update_job() {
  local s
  s="$(_un_script install-fleet-update-cron.sh)" || { _un_warn "install-fleet-update-cron.sh not found — update job kept"; return 0; }
  _un_do "update job: install-fleet-update-cron.sh --uninstall" bash "$s" --uninstall
}

# ── X5: units, exact names only ──────────────────────────────────────────────
_un_agent_name() {
  local a="${AGENT_NAME:-}" f
  f="$(fleet_deploy_dir)/agent.env"
  if [[ -z "$a" && -f "$f" ]]; then
    a="$(grep -E '^AGENT_NAME=' "$f" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
  fi
  # The same rule harness names follow: anything else (whitespace, '/', '..')
  # would build unit names outside the exact-name set, so it is refused.
  if [[ -n "$a" && ! "$a" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    _un_warn "AGENT_NAME '${a}' is not a valid unit-name component — per-agent units skipped"
    a=""
  fi
  printf '%s' "$a"
}

# Stop first; delete the unit file ONLY once the job is verifiably gone — a unit
# file removed while its service still runs leaves nothing to stop it with. A
# failure is returned, so _un_do counts it and the file stays.
_un_unload_plist() {
  local plist="$1" label
  label="$(basename "$plist" .plist)"
  # launchd exists only on Darwin; elsewhere the stray plist is just removed.
  if [[ "$(uname -s)" == "Darwin" ]]; then
    launchctl unload "$plist" 2>/dev/null || true
    if launchctl list "$label" >/dev/null 2>&1; then
      _un_warn "${label} is still loaded after unload — ${plist} kept; run: launchctl unload ${plist}"
      return 1
    fi
  fi
  rm -f "$plist"
}

_un_stop_user_unit() {
  systemctl --user disable --now "$1" 2>/dev/null || true
  if systemctl --user is-active --quiet "$1" 2>/dev/null; then
    _un_warn "$1 is still active after stop — unit file kept; run: systemctl --user disable --now $1"
    return 1
  fi
  rm -f "${HOME}/.config/systemd/user/$1"
}

_un_units() {
  local agent la ud label unit f kept="" reload=false
  agent="$(_un_agent_name)"
  la="${HOME}/Library/LaunchAgents"
  ud="${HOME}/.config/systemd/user"
  # Current names first, then the names an install before the rename still has.
  local labels="com.fleet.gateway com.fleet.dashboard com.hermes.fleet-gateway com.hermes.fleet-dashboard"  # the last two: old name
  local units="fleet-gateway.service fleet-dashboard.service steadfaste-fleet-dashboard.service hermes-cortex-dashboard.service hermes-fleet-dashboard.service"  # the last three: old name
  if [[ -n "$agent" ]]; then
    labels="${labels} com.fleet.gateway-${agent} com.hermes.fleet-gateway-${agent}"  # second is the old name
    units="${units} fleet-gateway-${agent}.service"
  fi
  for label in $labels; do
    if [[ -f "${la}/${label}.plist" ]]; then
      _un_do "launchd: unload + remove ${label}" _un_unload_plist "${la}/${label}.plist"
    fi
  done
  for unit in $units; do
    if [[ -f "${ud}/${unit}" ]]; then
      _un_do "systemd --user: disable + remove ${unit}" _un_stop_user_unit "$unit"
      reload=true
    fi
    if [[ -f "/etc/systemd/system/${unit}" ]]; then
      _un_say "system unit ${unit}: run it yourself (never run here):"
      _un_say "  sudo systemctl disable --now ${unit} && sudo rm /etc/systemd/system/${unit} && sudo systemctl daemon-reload"
    fi
  done
  if $reload; then
    _un_do "systemd --user: daemon-reload" systemctl --user daemon-reload
  fi
  for f in "${la}"/com.fleet.gateway-*.plist "${la}"/com.hermes.fleet-gateway-*.plist "${ud}"/fleet-gateway-*.service; do  # includes the old name
    [[ -f "$f" ]] || continue
    case " ${labels} ${units} " in
      *" $(basename "$f" .plist) "*|*" $(basename "$f") "*) continue ;;
    esac
    kept="${kept} ${f}"
  done
  if [[ -n "$kept" ]]; then
    _un_say "kept (not one of this host's exact fleet unit names):${kept}"
  fi
}

# ── X6: the purge guard ──────────────────────────────────────────────────────
# Evaluated in order; a refusal is final. Prints the refusal and returns 1.
_un_refuse() { echo "REFUSED: $*" >&2; return 1; }

_un_purge_guard() {
  local raw deploy home_c rec cand kind val here
  raw="$(fleet_deploy_dir)"
  # (0) the deploy dir itself
  deploy="$(fleet_abs "$raw" 2>/dev/null)" || \
    { _un_refuse "FLEET_DEPLOY_HOME points at ${raw}; set it to the deploy dir"; return 1; }
  home_c="$(fleet_abs "$HOME" 2>/dev/null || printf '%s' "$HOME")"
  if [[ "$deploy" == "/" || "$deploy" == "$home_c" ]] || fleet_path_inside "$home_c" "$deploy"; then
    _un_refuse "FLEET_DEPLOY_HOME points at ${deploy}; set it to the deploy dir"; return 1
  fi
  if [[ ! -f "${deploy}/.steadfaste-deploy" ]]; then
    _un_refuse "${deploy} has no .steadfaste-deploy sentinel — run \`fleet update\` once to write it, or remove ${deploy} manually"
    return 1
  fi
  rec="${deploy}/state/source-dir"
  # (a) recorded candidates and existing default clones vs the deploy dir
  for kind in FLEET_REPO record; do
    val=""
    if [[ "$kind" == "FLEET_REPO" ]]; then
      [[ -n "${FLEET_REPO:-}" ]] || continue
      val="$FLEET_REPO"
    else
      [[ -f "$rec" ]] || continue
      val="$(_fleet_read_record "$rec")"
    fi
    if ! fleet_abs "$val" >/dev/null 2>&1 || \
       fleet_path_inside "$val" "$deploy" || fleet_path_inside "$deploy" "$val"; then
      _un_guard_fix "$kind" "$val" "$rec"; return 1
    fi
  done
  for cand in "${HOME}/steadfaste-fleet" "${HOME}/git/steadfaste-fleet"; do
    [[ -e "$cand" ]] || continue
    if fleet_path_inside "$cand" "$deploy" || fleet_path_inside "$deploy" "$cand"; then
      _un_refuse "the clone ${cand} overlaps the deploy dir ${deploy} — move it out, then rerun"
      return 1
    fi
  done
  # (b) walk-up from this script: a real clone inside the deploy dir → refuse
  here="$_UN_HERE"
  while [[ -n "$here" && "$here" != "/" ]]; do
    if fleet_path_inside "$here" "$deploy" && [[ "$here" != "$deploy" ]] && \
       [[ -f "${here}/AGENTS.md" && -f "${here}/ops/scripts/fleet-update.sh" ]]; then
      if [[ -e "${here}/.git" ]]; then
        _un_refuse "a steadfaste-fleet clone lives inside the deploy dir: ${here} — move it out of ${deploy}, then rerun"
        return 1
      fi
      # without .git: the deployed copy — skipped
    fi
    here="${here%/*}"
    [[ -z "$here" ]] && here="/"
  done
  # (c) a recorded candidate that EXISTS but is not a clone, or a resolution error
  #     while one exists → refuse; all recorded candidates absent → proceed
  local any_exists=false
  for kind in FLEET_REPO record; do
    val=""
    if [[ "$kind" == "FLEET_REPO" ]]; then
      [[ -n "${FLEET_REPO:-}" ]] || continue
      val="$FLEET_REPO"
    else
      [[ -f "$rec" ]] || continue
      val="$(_fleet_read_record "$rec")"
    fi
    [[ -e "$val" ]] || continue
    any_exists=true
    if ! fleet_is_source_root "$val"; then
      _un_guard_fix "$kind" "$val" "$rec"; return 1
    fi
  done
  if $any_exists && ! fleet_resolve_source_dir uninstall >/dev/null 2>&1; then
    if [[ -n "${FLEET_REPO:-}" ]]; then
      _un_guard_fix FLEET_REPO "$FLEET_REPO" "$rec"
    else
      _un_guard_fix record "$(_fleet_read_record "$rec")" "$rec"
    fi
    return 1
  fi
  return 0
}

_un_guard_fix() {
  local kind="$1" val="$2" rec="$3"
  if [[ "$kind" == "FLEET_REPO" ]]; then
    _un_refuse "FLEET_REPO=${val} cannot be told apart from the deploy dir — unset FLEET_REPO"
  else
    _un_refuse "the recorded source dir ${val} cannot be told apart from the deploy dir — fix or remove ${rec}, then rerun"
  fi
}

# Data-bearing subpaths the purge destroys (listed before the prompt and in --dry-run).
_un_data_paths() {
  local deploy="$1" p any=false
  _un_say "--purge deletes ${deploy}, including its data:"
  for p in "${deploy}/data" "${deploy}/data/loop-governance.db" "${deploy}/state" "${deploy}"/gateway-*.yaml "${deploy}/logs"; do
    if [[ -e "$p" ]]; then
      _un_say "  ${p}"
      any=true
    fi
  done
  $any || _un_say "  (no data/, state/, gateway-*.yaml or logs/ present)"
}

_un_confirm_purge() {
  local deploy="$1" tty answer=""
  $UN_YES && return 0
  tty="$(fleet_seam FLEET_TTY)"
  if [[ -n "$tty" ]] && ( exec 3<"$tty" ) 2>/dev/null; then
    printf "Type 'purge' to delete %s: " "$deploy" >>"$tty" 2>/dev/null || true
    IFS= read -r answer <"$tty" || answer=""
    [[ "$answer" == "purge" ]] && return 0
    echo "not confirmed — nothing was deleted" >&2
    return 1
  fi
  echo "--purge needs a typed confirmation on a terminal, or --yes — nothing was deleted" >&2
  return 1
}

# ── X7: Hermes-side artifacts (the user's own runtime — kept) ────────────────
_un_hermes_side() {
  local hh="${HERMES_HOME:-${HOME}/.hermes}" p
  for p in "${hh}/SOUL.md" "${hh}/skills" "${hh}/scripts"; do
    [[ -e "$p" ]] && _un_say "kept (Hermes's own runtime; remove by hand if unwanted): ${p}"
  done
  return 0
}

_un_hermes_plugin_line() {
  local cfg="${HERMES_HOME:-${HOME}/.hermes}/config.yaml"
  if [[ -f "$cfg" ]] && grep -q "mycortex-command" "$cfg" 2>/dev/null; then
    _un_say "${cfg} still enables mycortex-command, whose dir $(fleet_deploy_dir)/plugins/mycortex-command was deleted — remove the \"- mycortex-command\" entry under plugins: enabled: in ${cfg}"
  fi
}

un_main() {
  _un_parse "$@"
  local deploy rows line name scripts
  deploy="$(fleet_deploy_dir)"
  $UN_DRY && _un_say "DRY RUN — nothing will be changed"

  if $UN_PURGE; then
    _un_purge_guard || exit 1
    deploy="$(fleet_abs "$deploy")"
    _un_data_paths "$deploy"
    if ! $UN_DRY; then
      _un_confirm_purge "$deploy" || exit 1
    fi
  fi

  rows="$(_un_wiring)" || { echo "uninstall.sh: cannot read the harness registry — nothing was changed" >&2; exit 1; }
  _UN_SRC="$(fleet_resolve_source_dir uninstall 2>/dev/null || true)"

  if [[ -n "$UN_NAMES" ]]; then
    for name in $UN_NAMES; do
      if ! printf '%s\n' "$rows" | cut -f1 | grep -qx "$name"; then
        echo "uninstall.sh: unknown harness '${name}' — try: fleet harness list" >&2
        exit 2
      fi
    done
    for name in $UN_NAMES; do
      scripts="$(printf '%s\n' "$rows" | awk -F'\t' -v n="$name" '$1 == n { print $2 }')"
      _un_remove_harness "$name" "$scripts"
      _un_do "${name}: write opt-out $(fleet_harness_optout_marker "$name")" _un_write_optout "$name"
      if [[ "$name" == "hermes" ]]; then
        _un_hermes_crons
      fi
    done
  else
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      name="${line%%	*}"
      scripts="${line#*	}"
      [[ "$scripts" == "$line" ]] && scripts=""
      _un_remove_harness "$name" "$scripts"
    done <<EOF_ROWS
$rows
EOF_ROWS
    if [[ -f "${HERMES_HOME:-${HOME}/.hermes}/cron/jobs.json" ]]; then
      _un_hermes_crons
    fi
    _un_update_job
    _un_git_hooks
    if $UN_ALL; then
      _un_units
    fi
    _un_hermes_side
    if $UN_PURGE; then
      if [[ $UN_FAILED -gt 0 ]]; then
        # The deploy dir holds the scripts a retry needs (_un_script and
        # _un_harness_py fall back to it): never delete it after a failure.
        _un_warn "deploy dir KEPT: ${deploy} — ${UN_FAILED} step(s) above failed; fix them and rerun --all --purge"
      else
        _un_do "delete the deploy dir ${deploy}" rm -rf "$deploy"
        _un_hermes_plugin_line
      fi
    fi
  fi
  if [[ $UN_FAILED -gt 0 ]]; then
    echo "uninstall.sh: ${UN_FAILED} step(s) failed — see above" >&2
    exit 1
  fi
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  un_main "$@"; exit $?
fi
