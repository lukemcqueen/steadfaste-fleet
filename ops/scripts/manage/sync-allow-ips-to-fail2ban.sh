#!/usr/bin/env bash
# sync-allow-ips-to-fail2ban.sh — keep fail2ban ignoreip in sync with the
# nginx manual allowlist.
#
# Reads /etc/nginx/allow-ips-manual.conf (via the shared fleet_security_lib
# parser), writes /etc/fail2ban/jail.d/00-allowlist.local with
#   ignoreip = 127.0.0.1/8 ::1 <every allow entry>
# and reloads fail2ban so the ignoreip takes effect immediately.
#
# (2026-12-08 incident) Before this, jail.local ignoreip held only a single
# manually-synced IP and was never kept in sync with allow-ips-manual.conf —
# so fail2ban could ban an IP the operator had already allow-listed in nginx,
# and the threat pipeline then made that temporary ban permanent.
#
# Usage:
#   bash sync-allow-ips-to-fail2ban.sh            # deploy drop-in + reload (needs root)
#   bash sync-allow-ips-to-fail2ban.sh --check    # print the drop-in content only
#
# Anything under /etc needs root; the script uses `sudo` for exactly the two
# privileged operations (write the drop-in, reload fail2ban) and no more.
set -euo pipefail

# Timezone-aware timestamp: honors HERMES_TIMEZONE (IANA), else system TZ.
ts() {
  if [[ -n "${HERMES_TIMEZONE:-}" ]]; then
    TZ="${HERMES_TIMEZONE}" date '+%Y-%m-%d %H:%M %Z'
  else
    date '+%Y-%m-%d %H:%M %Z'
  fi
}
log()   { echo "[$(ts) sync-allow-ips-to-fail2ban] $*"; }
error() { echo "[$(ts) sync-allow-ips-to-fail2ban] ✗ $*"; }

ALLOW_MANUAL="${ALLOW_MANUAL:-/etc/nginx/allow-ips-manual.conf}"
DROP_IN="${DROP_IN:-/etc/fail2ban/jail.d/00-allowlist.local}"
CHECK_ONLY="${1:-}"

# Resolve the shared security library (repo tree or deployed tree).
SECLIB=""
for cand in \
    "${FLEET_REPO:-${HOME}/steadfaste-fleet}/ops/scripts/manage/fleet_security_lib.py" \
    "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/fleet_security_lib.py" \
    "$(dirname "${BASH_SOURCE[0]}")/fleet_security_lib.py"; do
  if [ -f "$cand" ]; then SECLIB="$cand"; break; fi
done
if [ -z "$SECLIB" ]; then
  error "fleet_security_lib.py not found — cannot generate ignoreip"
  exit 1
fi

CONTENT="$(python3 "$SECLIB" ignoreip-content --allow-file "$ALLOW_MANUAL")"

if [ "$CHECK_ONLY" = "--check" ]; then
  log "── Check only — generated drop-in for ${DROP_IN} ──"
  printf '%s' "$CONTENT"
  exit 0
fi

log "── Syncing fail2ban ignoreip from ${ALLOW_MANUAL} ──"
# Write the drop-in atomically: temp file in the same dir, then rename.
TMP_DROP_IN="${DROP_IN}.new.$$"
if sudo -n tee "$TMP_DROP_IN" > /dev/null 2>&1 <<< "$CONTENT"; then
  :
else
  # No passwordless sudo — report the exact commands for the operator.
  error "no passwordless sudo — install the drop-in manually:"
  error "  sudo tee ${DROP_IN} << 'EOF'"
  printf '%s' "$CONTENT" | sed 's/^/  /' >&2
  error "  EOF"
  error "  sudo fail2ban-client reload"
  exit 2
fi
sudo -n chmod 644 "$TMP_DROP_IN"
sudo -n mv "$TMP_DROP_IN" "$DROP_IN"
log "  ✓ Wrote ${DROP_IN}"

if sudo -n fail2ban-client reload >/dev/null 2>&1; then
  log "  ✓ fail2ban reloaded — ignoreip now covers the manual allowlist"
else
  error "fail2ban-client reload failed — run manually: sudo fail2ban-client reload"
  exit 3
fi
