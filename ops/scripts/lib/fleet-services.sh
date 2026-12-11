#!/usr/bin/env bash
# fleet-services.sh — move the fleet's background services off their old names.
#
# Source this, then call `fleet_move_services` (all of them) or
# `fleet_move_launchd <name>` / `fleet_move_unit <old> <new>` (one).
# (docs/plans/fleet-naming.md, stage 3. Old names: com.hermes.<name> on macOS.)
#
# Rules: never leave both the old and the new job installed; a job the operator
# paused stays paused; if the new one does not start, the old one comes back.
# Returns non-zero when a service could not be moved (it keeps running as before).
#
# bash 3.2 compatible (macOS system bash).

_FLEET_SERVICES_LIB="${BASH_SOURCE[0]}"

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

fleet_move_launchd() {  # <name> — com.hermes.<name> (old name) to com.fleet.<name>
  local name="$1" dir="$HOME/Library/LaunchAgents" state
  local old="com.hermes.$1" new="com.fleet.$1" was_loaded=0 made=0 esc
  # macOS only: a caller on another runner must never reach launchctl.
  [[ "$(fleet_service_runner)" == launchd ]] || return 0
  state="$(_fs_state)"
  if [[ ! -f "$dir/$old.plist" ]]; then
    # An earlier run stopped between removing the old job and starting the new.
    if [[ -f "$state/$name.loading" && -f "$dir/$new.plist" ]]; then
      _fs_loaded "$new" || _fs_bootstrap "$new" "$dir/$new.plist" || {
        _fs_say "✗ $new is not loaded — launchctl bootstrap gui/$(id -u) $dir/$new.plist"
        return 1
      }
      rm -f "$state/$name.loading"
    fi
    return 0
  fi
  if [[ "${XPC_SERVICE_NAME:-}" == "$old" ]]; then
    _fs_say "… $old is running this update; it moves to $new when we exit"
    _fs_later fleet_move_launchd "$name"
    return 0
  fi
  mkdir -p "$state"
  if _fs_loaded "$old" || [[ -f "$state/$name.loading" ]]; then was_loaded=1; fi
  if [[ ! -f "$dir/$new.plist" ]]; then
    esc="${old//./\\.}"
    sed -e "s#$esc\([^-a-zA-Z0-9]\)#$new\1#g" -e "s#$esc\$#$new#" \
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
  mv "$dir/$old.plist" "$state/$old.plist"
  if [[ "$was_loaded" == 1 ]] && ! _fs_bootstrap "$new" "$dir/$new.plist"; then
    _fs_bootout "$new" || true
    mv "$dir/$new.plist" "$state/$new.plist.failed"
    mv "$state/$old.plist" "$dir/$old.plist"
    rm -f "$state/$name.loading"
    _fs_bootstrap "$old" "$dir/$old.plist" ||
      _fs_say "✗ could not restart $old either — launchctl bootstrap gui/$(id -u) $dir/$old.plist"
    _fs_say "✗ $new did not start — $old restored"
    return 1
  fi
  rm -f "$state/$name.loading"
  _fs_say "✓ service $old is now $new"
}

fleet_move_unit() {  # <old> <new> — systemd user units, without the suffix
  local old="$1" new="$2" dir="$HOME/.config/systemd/user" state primary=service
  local suffix enabled=0 active=0 ok=1 made=""
  state="$(_fs_state)"
  [[ -f "$dir/$old.service" || -f "$dir/$old.timer" ]] || return 0
  [[ -f "$dir/$old.timer" ]] && primary=timer
  if [[ "$primary" == service && -z "${FLEET_SERVICE_DEFERRED:-}" ]] &&
     grep -qs "/$old\.service" "${FLEET_SERVICE_CGROUP:-/proc/self/cgroup}"; then
    if ! _fs_later fleet_move_unit "$old" "$new"; then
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
      sed "s#${old//./\\.}#$new#g" "$dir/$old.$suffix" > "$dir/$new.$suffix"
      made="$made $suffix"
    fi
  done
  systemctl --user stop "$old.$primary" >/dev/null 2>&1 || true
  if systemctl --user is-active --quiet "$old.$primary"; then
    for suffix in $made; do rm -f "$dir/$new.$suffix"; done
    _fs_say "✗ $old did not stop — left as it is"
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
  _fs_say "✓ service $old is now $new"
}

fleet_move_services() {
  local rc=0 name plist
  case "$(fleet_service_runner)" in
    launchd)
      for name in fleet-update fleet-dashboard health-push fleet-gateway; do
        fleet_move_launchd "$name" || rc=1
      done
      # per-agent gateways: old name com.hermes.fleet-gateway-<agent>
      for plist in "$HOME"/Library/LaunchAgents/com.hermes.fleet-gateway-*.plist; do  # old name
        [[ -f "$plist" ]] || continue
        name="$(basename "$plist" .plist)"
        fleet_move_launchd "${name#com.hermes.}" || rc=1
      done
      ;;
    systemd)
      fleet_move_unit "com.hermes.fleet-update" fleet-update || rc=1  # old name
      fleet_move_unit "hermes-agent-worker" fleet-agent-worker || rc=1  # old name
      ;;
  esac
  return "$rc"
}
