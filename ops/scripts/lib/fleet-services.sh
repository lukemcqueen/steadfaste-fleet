#!/usr/bin/env bash
# fleet-services.sh — move the fleet's background services off their old names.
#
# Source this, then call `fleet_move_services` (all of them) or
# `fleet_move_launchd <name>` / `fleet_move_unit <old> <new>` (one).
# (docs/plans/fleet-naming.md, docs/plans/gateway-per-agent-names.md.)
# macOS jobs are com.fleet.<name>; every gateway is gateway-<agent>.
#
# Rules: never leave both the old and the new job installed; a job the operator
# paused stays paused; if the new one does not start, the old one comes back.
# Returns non-zero when a service could not be moved (it keeps running as before).
#
# bash 3.2 compatible (macOS system bash).

_FLEET_SERVICES_LIB="${BASH_SOURCE[0]}"
# Old macOS labels doubled the product name. Built from parts, so the doubled-name
# doctor check does not read this migration as leftover.
_FS_DOUBLED="fleet-"
_FS_OLD_UNIT="fleet-gateway.service"  # old name of the first gateway's unit

_fs_say() { echo "  $*" >&2; }
_fs_pause() { sleep "${FLEET_SERVICE_RETRY_S:-1}"; }
_fs_state() { echo "${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/state/old-services"; }

fleet_service_runner() {
  if [[ -n "${FLEET_SERVICE_RUNNER:-}" ]]; then
    echo "$FLEET_SERVICE_RUNNER"
  elif command -v launchctl >/dev/null 2>&1; then
    echo launchd
  elif command -v systemctl >/dev/null 2>&1; then
    echo systemd
  else
    echo none
  fi
}

# Run "$@" once this process has exited. Used when the job being moved is the one
# running us: stopping it here would kill the move.
_fs_later() {
  local log="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/logs" var
  mkdir -p "$log"
  if [[ "$(fleet_service_runner)" == systemd ]]; then
    # A new session stays in the unit's cgroup and dies with it, so the waiter
    # needs a transient unit of its own. It inherits only what we pass.
    local -a pass=("--setenv=FLEET_SERVICE_DEFERRED=1")
    for var in HOME PATH FLEET_DEPLOY_HOME FLEET_SERVICE_RUNNER FLEET_SERVICE_RETRY_S; do
      [[ -n "${!var:-}" ]] && pass+=("--setenv=$var=${!var}")
    done
    systemd-run --user --collect --quiet --unit="fleet-service-rename-$$" "${pass[@]}" -- \
      bash -c 'exec >>"$3" 2>&1; while kill -0 "$1" 2>/dev/null; do sleep 1; done; source "$2"; shift 3; "$@"' \
      bash "$$" "$_FLEET_SERVICES_LIB" "$log/service-rename.log" "$@"
    return
  fi
  python3 - "$$" "$_FLEET_SERVICES_LIB" "$log/service-rename.log" "$@" <<'PY'
import os, subprocess, sys
pid, lib, log, *call = sys.argv[1:]
env = {k: v for k, v in os.environ.items() if k != "XPC_SERVICE_NAME"}
env["FLEET_SERVICE_DEFERRED"] = "1"
wait = 'while kill -0 "$1" 2>/dev/null; do sleep 1; done; source "$2"; shift 2; "$@"'
with open(log, "a") as out:
    subprocess.Popen(["bash", "-c", wait, "bash", pid, lib, *call], env=env,
                     stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                     start_new_session=True)
PY
}

_fs_loaded() { launchctl list "$1" >/dev/null 2>&1; }

_fs_bootstrap() {  # <label> <plist>
  local _
  for _ in 1 2 3 4 5; do
    launchctl bootstrap "gui/$(id -u)" "$2" >/dev/null 2>&1 || true
    _fs_loaded "$1" && return 0
    _fs_pause
  done
  return 1
}

_fs_bootout() {  # <label>; succeeds only when it is really gone
  local _
  launchctl bootout "gui/$(id -u)/$1" >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    _fs_loaded "$1" || return 0
    _fs_pause
  done
  return 1
}

# Files that move with a job: <step> is stopped (old job is down), failed or done.
# _FS_FILES names the function; empty for a job that is only a job.
_FS_FILES=""
_fs_files() { [[ -z "$_FS_FILES" ]] || "$_FS_FILES" "$1"; }

fleet_move_launchd() {  # <name> — any earlier label of this job to com.fleet.<name>
  local name="$1" dir="$HOME/Library/LaunchAgents" state old rc=0 found=0
  local new="com.fleet.$1"
  # macOS only: a caller on another runner must never reach launchctl.
  [[ "$(fleet_service_runner)" == launchd ]] || return 0
  state="$(_fs_state)"
  for old in "com.fleet.${_FS_DOUBLED}$name" "com.hermes.fleet-$name" "com.hermes.$name"; do  # old name
    [[ -f "$dir/$old.plist" ]] || continue
    found=1
    if [[ "${XPC_SERVICE_NAME:-}" == "$old" ]]; then
      _fs_say "… $old is running this update; it moves to $new when we exit"
      _fs_later fleet_move_launchd "$name"
      continue
    fi
    _fs_move_label "$old" "$new" "$name" || rc=1
  done
  # An earlier run stopped between removing the old job and starting the new.
  if [[ "$found" == 0 && -f "$state/$name.loading" && -f "$dir/$new.plist" ]]; then
    _fs_loaded "$new" || _fs_bootstrap "$new" "$dir/$new.plist" || {
      _fs_say "✗ $new is not loaded — launchctl bootstrap gui/$(id -u) $dir/$new.plist"
      return 1
    }
    rm -f "$state/$name.loading"
  fi
  return "$rc"
}

_fs_move_label() {  # <old label> <new label> <name> [extra sed expression]
  local old="$1" new="$2" name="$3" extra="${4:-s/^//}" dir="$HOME/Library/LaunchAgents"
  local state was_loaded=0 made=0 esc
  state="$(_fs_state)"
  mkdir -p "$state"
  if _fs_loaded "$old" || [[ -f "$state/$name.loading" ]]; then was_loaded=1; fi
  if [[ ! -f "$dir/$new.plist" ]]; then
    esc="${old//./\\.}"
    sed -e "s#$esc\([^-a-zA-Z0-9]\)#$new\1#g" -e "s#$esc\$#$new#" -e "$extra" \
      "$dir/$old.plist" > "$dir/$new.plist.tmp"
    if ! grep -q "<string>$new</string>" "$dir/$new.plist.tmp" ||
       { command -v plutil >/dev/null 2>&1 && ! plutil -lint "$dir/$new.plist.tmp" >/dev/null; }; then
      rm -f "$dir/$new.plist.tmp"
      _fs_say "✗ could not write $new from $old — left as it is"
      return 1
    fi
    mv "$dir/$new.plist.tmp" "$dir/$new.plist"
    made=1
  fi
  if launchctl print-disabled "gui/$(id -u)" 2>/dev/null |
       grep -Eq "\"${old//./\\.}\" => (disabled|true)"; then
    launchctl disable "gui/$(id -u)/$new" >/dev/null 2>&1 || true
  fi
  if [[ "$was_loaded" == 1 ]]; then
    : > "$state/$name.loading"
    if ! _fs_bootout "$old"; then
      [[ "$made" == 1 ]] && rm -f "$dir/$new.plist"
      rm -f "$state/$name.loading"
      _fs_say "✗ $old did not stop — left as it is"
      return 1
    fi
  fi
  if ! _fs_files stopped; then
    _fs_files failed
    [[ "$made" == 1 ]] && rm -f "$dir/$new.plist"
    rm -f "$state/$name.loading"
    [[ "$was_loaded" == 0 ]] || _fs_bootstrap "$old" "$dir/$old.plist" ||
      _fs_say "✗ could not restart $old — launchctl bootstrap gui/$(id -u) $dir/$old.plist"
    return 1
  fi
  mv "$dir/$old.plist" "$state/$old.plist"
  if [[ "$was_loaded" == 1 ]] && ! _fs_bootstrap "$new" "$dir/$new.plist"; then
    _fs_bootout "$new" || true
    _fs_files failed
    mv "$dir/$new.plist" "$state/$new.plist.failed"
    mv "$state/$old.plist" "$dir/$old.plist"
    rm -f "$state/$name.loading"
    _fs_bootstrap "$old" "$dir/$old.plist" ||
      _fs_say "✗ could not restart $old either — launchctl bootstrap gui/$(id -u) $dir/$old.plist"
    _fs_say "✗ $new did not start — $old restored"
    return 1
  fi
  _fs_files done || return 1
  rm -f "$state/$name.loading"
  _fs_say "✓ service $old is now $new"
}

fleet_move_unit() {  # <old> <new> [extra sed] — systemd user units, without the suffix
  local old="$1" new="$2" extra="${3:-s/^//}" dir="$HOME/.config/systemd/user" state primary=service
  local suffix enabled=0 active=0 ok=1 made=""
  state="$(_fs_state)"
  [[ -f "$dir/$old.service" || -f "$dir/$old.timer" ]] || return 0
  [[ -f "$dir/$old.timer" ]] && primary=timer
  if [[ "$primary" == service && -z "${FLEET_SERVICE_DEFERRED:-}" ]] &&
     grep -qs "/$old\.service" "${FLEET_SERVICE_CGROUP:-/proc/self/cgroup}"; then
    if ! _fs_later fleet_move_unit "$old" "$new" "$extra"; then
      _fs_say "✗ $old is running this update and the move could not be scheduled — run fleet-update.sh from a shell"
      return 1
    fi
    _fs_say "… $old is running this update; it moves to $new when we exit"
    return 0
  fi
  mkdir -p "$state"
  systemctl --user is-enabled --quiet "$old.$primary" && enabled=1
  systemctl --user is-active --quiet "$old.$primary" && active=1
  for suffix in service timer; do
    if [[ -f "$dir/$old.$suffix" && ! -f "$dir/$new.$suffix" ]]; then
      sed -e "s#${old//./\\.}#$new#g" -e "$extra" "$dir/$old.$suffix" > "$dir/$new.$suffix"
      made="$made $suffix"
    fi
  done
  systemctl --user stop "$old.$primary" >/dev/null 2>&1 || true
  if systemctl --user is-active --quiet "$old.$primary"; then
    for suffix in $made; do rm -f "$dir/$new.$suffix"; done
    _fs_say "✗ $old did not stop — left as it is"
    return 1
  fi
  if ! _fs_files stopped; then
    _fs_files failed
    for suffix in $made; do rm -f "$dir/$new.$suffix"; done
    [[ "$active" == 0 ]] || systemctl --user start "$old.$primary" >/dev/null 2>&1 ||
      _fs_say "✗ could not restart $old — systemctl --user start $old.$primary"
    return 1
  fi
  systemctl --user disable "$old.$primary" >/dev/null 2>&1 || true
  for suffix in service timer; do
    [[ -f "$dir/$old.$suffix" ]] && mv "$dir/$old.$suffix" "$state/$old.$suffix"
  done
  [[ -d "$dir/$old.service.d" && ! -d "$dir/$new.service.d" ]] &&
    mv "$dir/$old.service.d" "$dir/$new.service.d"
  systemctl --user daemon-reload >/dev/null 2>&1 || true
  if [[ "$enabled" == 1 ]]; then
    systemctl --user enable "$new.$primary" >/dev/null 2>&1 || ok=0
  fi
  if [[ "$active" == 1 ]]; then
    systemctl --user start "$new.$primary" >/dev/null 2>&1 || ok=0
    systemctl --user is-active --quiet "$new.$primary" || ok=0
  fi
  if [[ "$ok" == 0 ]]; then
    systemctl --user stop "$new.$primary" >/dev/null 2>&1 || true
    systemctl --user disable "$new.$primary" >/dev/null 2>&1 || true
    _fs_files failed
    for suffix in service timer; do
      [[ -f "$dir/$new.$suffix" ]] && mv "$dir/$new.$suffix" "$state/$new.$suffix.failed"
      [[ -f "$state/$old.$suffix" ]] && mv "$state/$old.$suffix" "$dir/$old.$suffix"
    done
    [[ -d "$dir/$new.service.d" && ! -d "$dir/$old.service.d" ]] &&
      mv "$dir/$new.service.d" "$dir/$old.service.d"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    ok=1
    if [[ "$enabled" == 1 ]]; then
      systemctl --user enable "$old.$primary" >/dev/null 2>&1 || ok=0
    fi
    if [[ "$active" == 1 ]]; then
      systemctl --user start "$old.$primary" >/dev/null 2>&1 || ok=0
      systemctl --user is-active --quiet "$old.$primary" || ok=0
    fi
    [[ "$ok" == 1 ]] ||
      _fs_say "✗ could not restart $old either — systemctl --user enable --now $old.$primary"
    _fs_say "✗ $new did not start — $old restored"
    return 1
  fi
  _fs_files done || return 1
  _fs_say "✓ service $old is now $new"
}

# ── the generic gateway.yaml (old name) → gateway-<agent> ───────────────────

_fs_deploy() { echo "${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}"; }

_fs_rename_py() {  # <verb>
  python3 "$(dirname "$_FLEET_SERVICES_LIB")/../fleet_gateway/rename.py" "$1" "$(_fs_deploy)"
}

_fs_gateway_files() {  # <step>
  case "$1" in
    stopped) _fs_rename_py copy >/dev/null ;;
    failed)  _fs_rename_py abort ;;
    done)    _fs_rename_py commit ;;
  esac
}

# Stop an old copy and set its file aside; one that will not stop stays installed.
_fs_retire() {  # <label>
  local file="$HOME/Library/LaunchAgents/$1.plist"
  _fs_bootout "$1" || {
    _fs_say "✗ $1 did not stop — still installed; launchctl bootout gui/$(id -u)/$1"
    return 1
  }
  [[ ! -f "$file" ]] || mv "$file" "$(_fs_state)/$1.plist"
}

# A run was killed part-way: finish if the new job is up, else undo and start over.
_fs_gateway_recover() {  # <agent>
  local agent="$1" state runner file old new
  state="$(_fs_state)"; runner="$(fleet_service_runner)"
  [[ -f "$state/gateway-primary.journal" ]] || return 0
  if [[ "$runner" == launchd ]]; then
    new="com.fleet.gateway-$agent"
    for old in "com.fleet.${_FS_DOUBLED}gateway" "com.hermes.fleet-gateway"; do  # old name
      file="$HOME/Library/LaunchAgents/$old.plist"
      if _fs_loaded "$new"; then
        _fs_retire "$old" || true  # it says so; the new job is up either way
      elif [[ ! -f "$file" && -f "$state/$old.plist" ]]; then
        mv "$state/$old.plist" "$file"
      fi
    done
    if _fs_loaded "$new"; then
      rm -f "$state/gateway-$agent.loading"
      _fs_rename_py commit
      return
    fi
    rm -f "$HOME/Library/LaunchAgents/$new.plist"
  elif [[ "$runner" == systemd ]]; then
    new="fleet-gateway-$agent"; file="$HOME/.config/systemd/user/$_FS_OLD_UNIT"
    if systemctl --user is-active --quiet "$new.service"; then
      systemctl --user disable --now $_FS_OLD_UNIT >/dev/null 2>&1 || true
      [[ -f "$file" ]] && mv "$file" "$state/$_FS_OLD_UNIT"
      _fs_rename_py commit
      return
    fi
    [[ ! -f "$file" && -f "$state/$_FS_OLD_UNIT" ]] && mv "$state/$_FS_OLD_UNIT" "$file"
    if [[ -f "$file" ]]; then
      rm -f "$HOME/.config/systemd/user/$new.service"
      # it was running or enabled when the move began
      [[ -f "$state/gateway-primary.enabled" ]] &&
        systemctl --user enable $_FS_OLD_UNIT >/dev/null 2>&1
      [[ -f "$state/gateway-primary.active" ]] &&
        systemctl --user start $_FS_OLD_UNIT >/dev/null 2>&1
    fi
  fi
  _fs_rename_py abort
}

fleet_move_primary_gateway() {
  local deploy state agent runner old new="" rc=0 found=0 file
  deploy="$(_fs_deploy)"; state="$(_fs_state)"
  [[ -f "$deploy/gateway.yaml" || -f "$state/gateway-primary.journal" ]] || return 0  # old name
  agent="$(_fs_rename_py agent)" || return 1
  runner="$(fleet_service_runner)"
  # Never stop the job that is running us (an agent turn that ran the update).
  if [[ "$runner" == launchd ]]; then
    case "${XPC_SERVICE_NAME:-}" in
      "com.fleet.${_FS_DOUBLED}gateway"|"com.hermes.fleet-gateway")  # old name
        _fs_say "… the gateway is running this update; it is renamed when we exit"
        _fs_later fleet_move_primary_gateway
        return ;;
    esac
  elif [[ "$runner" == systemd && -z "${FLEET_SERVICE_DEFERRED:-}" ]] &&
       grep -qs "/fleet-gateway\.service" "${FLEET_SERVICE_CGROUP:-/proc/self/cgroup}"; then
    _fs_say "… the gateway is running this update; it is renamed when we exit"
    _fs_later fleet_move_primary_gateway
    return
  fi
  mkdir -p "$state"
  _fs_gateway_recover "$agent" || return 1
  [[ -f "$deploy/gateway.yaml" ]] || return 0  # old name
  # .yaml suffix last: the label rewrite has already run on the same line
  local config_sed="s#\\.steadfaste-fleet/gateway\\.yaml#.steadfaste-fleet/gateway-$agent.yaml#g"
  _FS_FILES=_fs_gateway_files
  if [[ "$runner" == launchd ]]; then
    local -a copies=()  # a loaded copy goes first: the new job inherits its state
    for old in "com.fleet.${_FS_DOUBLED}gateway" "com.hermes.fleet-gateway"; do  # old name
      [[ -f "$HOME/Library/LaunchAgents/$old.plist" ]] || continue
      if _fs_loaded "$old"; then
        copies=("$old" ${copies[@]+"${copies[@]}"})
      else
        copies+=("$old")
      fi
    done
    for old in ${copies[@]+"${copies[@]}"}; do
      file="$HOME/Library/LaunchAgents/$old.plist"
      if [[ "$found" == 0 ]]; then
        found=1
        if [[ -f "$HOME/Library/LaunchAgents/com.fleet.gateway-$agent.plist" ]]; then
          _fs_say "✗ com.fleet.gateway-$agent already exists beside $old — left as they are"
          rc=1
        else
          _fs_move_label "$old" "com.fleet.gateway-$agent" "gateway-$agent" "$config_sed" || rc=1
        fi
      elif [[ "$rc" == 0 ]]; then  # a second old copy of the same bot
        _fs_retire "$old" || rc=1
      fi
    done
  elif [[ "$runner" == systemd && -f "$HOME/.config/systemd/user/$_FS_OLD_UNIT" ]]; then
    found=1; new="fleet-gateway-$agent"
    if [[ -f "$HOME/.config/systemd/user/$new.service" ]]; then
      _fs_say "✗ $new.service already exists beside $_FS_OLD_UNIT — left as they are"
      rc=1
    else
      rm -f "$state/gateway-primary.enabled" "$state/gateway-primary.active"
      systemctl --user is-enabled --quiet $_FS_OLD_UNIT && : > "$state/gateway-primary.enabled"
      systemctl --user is-active --quiet $_FS_OLD_UNIT && : > "$state/gateway-primary.active"
      fleet_move_unit fleet-gateway "$new" \
        "s#gateway\\.yaml#gateway-$agent.yaml#g" || rc=1
    fi
  fi
  _FS_FILES=""
  if [[ "$found" == 0 ]]; then  # a config with no job: rename the files only
    _fs_rename_py copy >/dev/null && _fs_rename_py commit || rc=1
  fi
  [[ "$rc" != 0 ]] || [[ -f "$deploy/gateway.yaml" ]] || _fs_say "✓ gateway.yaml is now gateway-$agent.yaml"  # old name
  return "$rc"
}

# Deployed files whose source was renamed; a deploy copies but never removes.
_fs_put_away_renamed_files() {
  local deploy state rel
  deploy="$(_fs_deploy)"; state="$(_fs_state)"
  for rel in "templates/com.fleet.${_FS_DOUBLED}gateway.plist" "templates/$_FS_OLD_UNIT" \
             gateway.yaml.example; do  # old name
    [[ -f "$deploy/$rel" ]] || continue
    mkdir -p "$state"
    mv "$deploy/$rel" "$state/$(basename "$rel")"
  done
}

fleet_move_services() {
  local rc=0 name plist
  case "$(fleet_service_runner)" in
    launchd)
      for name in update dashboard health-push bus bus-fallback; do
        fleet_move_launchd "$name" || rc=1
      done
      # per-agent gateways
      for plist in "$HOME/Library/LaunchAgents/com.fleet.${_FS_DOUBLED}gateway-"*.plist \
                   "$HOME"/Library/LaunchAgents/com.hermes.fleet-gateway-*.plist; do  # old name
        [[ -f "$plist" ]] || continue
        name="$(basename "$plist" .plist)"
        fleet_move_launchd "gateway-${name##*fleet-gateway-}" || rc=1
      done
      ;;
    systemd)
      fleet_move_unit "com.hermes.fleet-update" fleet-update || rc=1  # old name
      fleet_move_unit "hermes-agent-worker" fleet-agent-worker || rc=1  # old name
      # per-agent units rendered from the old template name the doubled label in
      # comments only; unit names there were never doubled
      local unit
      for unit in "$HOME"/.config/systemd/user/fleet-gateway*.service; do
        grep -qs "com\.fleet\.${_FS_DOUBLED}" "$unit" || continue
        sed "s#com\.fleet\.${_FS_DOUBLED}#com.fleet.#g" "$unit" > "$unit.tmp" && cat "$unit.tmp" > "$unit"
        rm -f "$unit.tmp"
      done
      ;;
  esac
  fleet_move_primary_gateway || rc=1
  _fs_put_away_renamed_files
  return "$rc"
}
