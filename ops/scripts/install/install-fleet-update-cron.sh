#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  install-fleet-update-cron.sh — Register daily auto-update
#
#  Creates a system-level cron job (launchd / systemd timer /
#  crontab) that runs fleet-update.sh daily at 3am.
#  The job is silent when nothing changed and writes
#  ~/.steadfaste-fleet/state/last-update.{json,txt} on changes.
#
#  The operator (Luke role) is notified by whatever delivery
#  channel the cron is configured with. When the cron's output
#  reaches the operator, they see what changed and whether any
#  services were restarted.
#
#  The job runs with FLEET_REPO = the CURRENT source-dir record (resolved with
#  fleet_resolve_source_dir cli), and every install REWRITES the job, so a
#  re-install from another clone re-points the update at it (plan I5).
#
#  Usage:
#    bash install-fleet-update-cron.sh
#    bash install-fleet-update-cron.sh --uninstall
# ─────────────────────────────────────────────────────────────
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
usage() { echo "Usage: $(basename "$0") [--uninstall]"; }
case "${1:-}" in
  ""|--uninstall) ;;
  --help|-h) usage; exit 0 ;;
  *) echo "install-fleet-update-cron: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "install-fleet-update-cron: unexpected argument: $2" >&2; usage >&2; exit 2
fi
# Repo layout: os-config.sh is a sibling. Deployed layout (<deploy>/scripts/):
# it lives in scripts/install/.
for _inc_dir in "${SCRIPT_DIR}" "${SCRIPT_DIR}/install"; do
  if [[ -f "${_inc_dir}/os-config.sh" && -f "${_inc_dir}/paths.inc.sh" ]]; then break; fi
done
# shellcheck source=os-config.sh
source "${_inc_dir}/os-config.sh"
# shellcheck source=paths.inc.sh
source "${_inc_dir}/paths.inc.sh"

source "${SCRIPT_DIR}/../lib/fleet-services.sh" 2>/dev/null || source "${SCRIPT_DIR}/lib/fleet-services.sh"
# launchd labels are reverse-DNS; systemd units and the other runners are not.
SERVICE_NAME="com.fleet.update"
[[ "$FLEET_OS" == "macos" ]] || SERVICE_NAME="fleet-update"
OLD_SERVICE_NAME="com.hermes.fleet-update"  # old name
UPDATE_SCRIPT="$(fleet_deploy_dir)/scripts/fleet-update.sh"
STATE_DIR="$(fleet_deploy_dir)/state"
FLEET_REPO_LINE=""

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; RESET='\033[0m'
info()  { printf "${GREEN}✓${RESET} %s\n" "$*"; }
warn()  { printf "${YELLOW}⚠${RESET} %s\n" "$*"; }
error() { printf "${RED}✗${RESET} %s\n" "$*"; }

# _cron_safe_path <label> <path> — refuse a path holding & < > % " ' \ $ ` or a
# control character (newline, tab, …): each breaks one of the three job formats.
_cron_safe_path() {
  local label="$1" p="$2"
  case "$p" in
    *[\&\<\>%\"\'\\\$\`]*|*[[:cntrl:]]*)
      error "the ${label} '${p}' contains a character the update job cannot carry (& < > % \" ' \\ \$ \` or a control character)"
      error "  move it to a plain path (letters, digits, spaces, / . _ - + @ , ~) and rerun"
      return 1 ;;
  esac
  return 0
}

install_cron() {
  if [[ ! -f "$UPDATE_SCRIPT" ]]; then
    error "fleet-update.sh not found at ${UPDATE_SCRIPT}"
    error "Install Steadfaste Fleet first, then run this script."
    return 1
  fi
  # The source dir the job deploys from — the current record (or what the
  # resolution order finds). An invalid record is fatal here as everywhere.
  FLEET_REPO_LINE="$(fleet_resolve_source_dir cli)" || {
    error "cannot resolve the source dir for the update job (see above)"
    return 1
  }
  # The paths go into a plist (XML), a systemd unit (specifiers, quoting) and a
  # crontab line (/bin/sh; `%` is a newline there). Rather than three escapers, a
  # path carrying a character any of them treats specially is refused by name.
  _cron_safe_path "source dir" "$FLEET_REPO_LINE" || return 1
  _cron_safe_path "deploy dir" "$(fleet_deploy_dir)" || return 1
  mkdir -p "$STATE_DIR"

  case "$FLEET_OS" in
    macos)   fleet_move_launchd update || return 1 ;;
    linux)   fleet_move_unit "$OLD_SERVICE_NAME" "$SERVICE_NAME" || return 1 ;;
    windows) _remove_old_windows_task || return 1 ;;
  esac
  if [[ "$FLEET_OS" == "macos" ]]; then
    _install_launchd
  elif [[ "$FLEET_OS" == "linux" ]]; then
    _install_systemd
  elif [[ "$FLEET_OS" == "windows" ]]; then
    _install_windows
  else
    warn "Unsupported OS: ${FLEET_OS} — falling back to crontab"
    _install_crontab
  fi
}

uninstall_cron() {
  case "$FLEET_OS" in
    macos) fleet_move_launchd update ||
             warn "${OLD_SERVICE_NAME} could not be moved and is still installed" ;;
    linux) fleet_move_unit "$OLD_SERVICE_NAME" "$SERVICE_NAME" ||
             warn "${OLD_SERVICE_NAME} could not be moved and is still installed" ;;
    windows) _remove_old_windows_task || true ;;
  esac
  if [[ "$FLEET_OS" == "macos" ]]; then
    _uninstall_launchd
  elif [[ "$FLEET_OS" == "linux" ]]; then
    _uninstall_systemd
  elif [[ "$FLEET_OS" == "windows" ]]; then
    _uninstall_windows
  else
    _uninstall_crontab
  fi
}

# ── macOS (launchd) ──────────────────────────────────────────
_install_launchd() {
  local plist_dest="${HOME}/Library/LaunchAgents/${SERVICE_NAME}.plist"
  mkdir -p "$(dirname "$plist_dest")"
  # Rewrite = unload the old job first (load would refuse a loaded label).
  [[ -f "$plist_dest" ]] && launchctl unload "$plist_dest" 2>/dev/null || true
  # Daily 3am = StartCalendarInterval with Hour=3, Minute=0 (no Weekday = every day)
  cat > "$plist_dest" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${SERVICE_NAME}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${UPDATE_SCRIPT}</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>FLEET_REPO</key>
        <string>${FLEET_REPO_LINE}</string>
    </dict>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>3</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>${STATE_DIR}/cron-output.log</string>
    <key>StandardErrorPath</key>
    <string>${STATE_DIR}/cron-error.log</string>
    <key>RunAtLoad</key>
    <false/>
    <key>KeepAlive</key>
    <false/>
</dict>
</plist>
PLIST
  chmod 644 "$plist_dest"
  launchctl load "$plist_dest" 2>/dev/null || true
  info "launchd plist installed: ${SERVICE_NAME} (daily 3am)"
}

_uninstall_launchd() {
  local plist="${HOME}/Library/LaunchAgents/${SERVICE_NAME}.plist"
  launchctl unload "$plist" 2>/dev/null || true
  rm -f "$plist"
  info "launchd plist removed: ${SERVICE_NAME}"
}

# ── Linux (systemd user timer) ────────────────────────────────
_install_systemd() {
  local unit_dir="${HOME}/.config/systemd/user"
  mkdir -p "$unit_dir"

  # Service unit
  cat > "${unit_dir}/${SERVICE_NAME}.service" <<UNIT
[Unit]
Description=Steadfaste Fleet Weekly Update
After=network.target

[Service]
Type=oneshot
Environment="FLEET_REPO=${FLEET_REPO_LINE}"
ExecStart="${UPDATE_SCRIPT}"
StandardOutput=append:${STATE_DIR}/cron-output.log
StandardError=append:${STATE_DIR}/cron-error.log
UNIT

  # Timer unit — daily 3am
  cat > "${unit_dir}/${SERVICE_NAME}.timer" <<TIMER
[Unit]
Description=Steadfaste Fleet Daily Update Timer

[Timer]
OnCalendar=03:00:00
Persistent=true

[Install]
WantedBy=default.target
TIMER

  systemctl --user daemon-reload 2>/dev/null || true
  systemctl --user enable "${SERVICE_NAME}.timer" 2>/dev/null || true
  systemctl --user start "${SERVICE_NAME}.timer" 2>/dev/null || true
  info "systemd timer installed: ${SERVICE_NAME} (daily 3am)"
}

_uninstall_systemd() {
  systemctl --user stop "${SERVICE_NAME}.timer" 2>/dev/null || true
  systemctl --user disable "${SERVICE_NAME}.timer" 2>/dev/null || true
  rm -f "${HOME}/.config/systemd/user/${SERVICE_NAME}.service"
  rm -f "${HOME}/.config/systemd/user/${SERVICE_NAME}.timer"
  systemctl --user daemon-reload 2>/dev/null || true
  info "systemd timer removed: ${SERVICE_NAME}"
}

# ── Windows (scheduled task) ─────────────────────────────────
_install_windows() {
  powershell -Command "
    \$action = New-ScheduledTaskAction -Execute 'bash.exe' -Argument '${UPDATE_SCRIPT//\//\\}'
    \$trigger = New-ScheduledTaskTrigger -Daily -At 3am
    \$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName '${SERVICE_NAME}' -Action \$action -Trigger \$trigger -Principal \$principal -Force
  " 2>/dev/null && info "Windows scheduled task installed: ${SERVICE_NAME} (daily 3am)" \
    || warn "Could not install Windows scheduled task — try running as Administrator"
}

# An absent old task is fine; one that survives removal would update twice.
_remove_old_windows_task() {
  powershell -Command "Unregister-ScheduledTask -TaskName '${OLD_SERVICE_NAME}' -Confirm:\$false" 2>/dev/null || true
  if powershell -Command "Get-ScheduledTask -TaskName '${OLD_SERVICE_NAME}' -ErrorAction Stop" >/dev/null 2>&1; then
    error "could not remove the scheduled task ${OLD_SERVICE_NAME} — remove it as Administrator"
    return 1
  fi
}

_uninstall_windows() {
  powershell -Command "Unregister-ScheduledTask -TaskName '${SERVICE_NAME}' -Confirm:\$false" 2>/dev/null || true
  info "Windows scheduled task removed: ${SERVICE_NAME}"
}

# ── Crontab fallback ─────────────────────────────────────────
# The line carries a trailing "# <SERVICE_NAME>" tag so a rewrite replaces it (and
# a legacy untagged line naming the same fleet-update.sh) instead of appending.
_install_crontab() {
  # POSIX single quotes (cron runs /bin/sh, which does not parse bash's $'…'); the
  # paths hold no quote or % (_cron_safe_path), so this quoting is complete.
  local cron_line="0 3 * * * FLEET_REPO='${FLEET_REPO_LINE}' '${UPDATE_SCRIPT}' >> '${STATE_DIR}/cron-output.log' 2>> '${STATE_DIR}/cron-error.log' # ${SERVICE_NAME}"
  (crontab -l 2>/dev/null | grep -v -F -e "${SERVICE_NAME}" -e "${UPDATE_SCRIPT}" || true; echo "${cron_line}") | crontab -
  info "crontab entry installed: ${SERVICE_NAME} (daily 3am, FLEET_REPO=${FLEET_REPO_LINE})"
}

_uninstall_crontab() {
  (crontab -l 2>/dev/null | grep -v -F -e "${SERVICE_NAME}" -e "${UPDATE_SCRIPT}" || true) | crontab - 2>/dev/null || true
  info "crontab entry removed: ${SERVICE_NAME}"
}

# ── Main ────────────────────────────────────────────────────
case "${1:-}" in
  --uninstall) uninstall_cron ;;
  *)           install_cron ;;
esac
