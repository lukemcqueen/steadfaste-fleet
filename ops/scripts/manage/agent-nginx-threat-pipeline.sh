#!/usr/bin/env bash

# Timezone-aware timestamp: honors HERMES_TIMEZONE (IANA), else system TZ.
ts() {
  if [[ -n "${HERMES_TIMEZONE:-}" ]]; then
    TZ="${HERMES_TIMEZONE}" date '+%Y-%m-%d %H:%M %Z'
  else
    date '+%Y-%m-%d %H:%M %Z'
  fi
}
# nginx-threat-pipeline.sh — Extract, block, commit, push
#
# Pipeline: scan logs → collect fail2ban bans → deploy → commit → push
# Always reports status (never silent — security exception).
# Cross-platform: Linux + macOS (Intel and Apple Silicon).
# Schedule: daily at 5 AM via cron (no_agent: true).
#
# IMPORTANT: All IP collection paths filter out RFC 1918 private/reserved
# ranges (127.x, 10.x, 172.16-31.x, 192.168.x, 0.x, 169.254.x, 224.x, 240.x).
# This prevents LAN IPs (gateway, internal services) from being added to the
# public blocklist when fail2ban bans the router's NAT IP.
set -euo pipefail

# ── Sanctioned pipeline commits/pushes (2026-08-05) ─────────
# This script previously used `git commit --no-verify` +
# `git push --no-verify` and forged a governance lock file — the
# escape hatch was abused (34 logged no-verify events fleet-wide,
# 20 reached origin). Now:
#   • A FRESH MARKER (~/.steadfaste-fleet/state/.pipeline-commit, < 10 min)
#     + allowlist-only staged files makes the pre-commit hook sanction
#     the commit: reflexion/lock gates are skipped, but the append-only
#     guard, adversarial scan, secret-leak scan and SCORING still run.
#   • pre-push sanctions pushes whose ENTIRE range is pipeline commits.
# No --no-verify anywhere: a pipeline commit is a recorded, scored commit.
_PIPE_MARKER="${HOME}/.steadfaste-fleet/state/.pipeline-commit"
_create_pipe_marker() { mkdir -p "${HOME}/.steadfaste-fleet/state"; : > "$_PIPE_MARKER"; }
_remove_pipe_marker() { rm -f "$_PIPE_MARKER"; }
trap '_remove_pipe_marker' EXIT

# ── Guard: abort any stale git operations before proceeding ──
if git -C "${FLEET_REPO:-${HOME}/steadfaste-fleet}" rev-parse --git-dir &>/dev/null; then
  if git -C "${FLEET_REPO:-${HOME}/steadfaste-fleet}" rebase --show-current &>/dev/null 2>&1; then
    echo "[$(ts) nginx-threat-pipeline] ⚠ Stale rebase detected — aborting"
    git -C "${FLEET_REPO:-${HOME}/steadfaste-fleet}" rebase --abort 2>/dev/null || true
  fi
  # Clear any unfinished merge/revert/cherry-pick state
  git -C "${FLEET_REPO:-${HOME}/steadfaste-fleet}" cherry-pick --quit 2>/dev/null || true
  git -C "${FLEET_REPO:-${HOME}/steadfaste-fleet}" merge --quit 2>/dev/null || true
fi

# Resolve the repo root robustly (same rule as deploy-blocked-ips.sh): env
# override wins, then derive from this script's location (works from both the
# repo working tree and the deployed tree), then fall back to ~/steadfaste-fleet.
FLEET_REPO="${FLEET_REPO:-}"
if [ -z "$FLEET_REPO" ] || [ ! -d "$FLEET_REPO/.git" ]; then
  FLEET_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd 2>/dev/null || true)"
fi
if [ -z "$FLEET_REPO" ] || [ ! -d "$FLEET_REPO/.git" ]; then
  FLEET_REPO="${HOME}/steadfaste-fleet"
fi
SCANNER="${FLEET_REPO}/ops/scripts/manage/nginx-security-scanner.sh"
SUBMIT_FILE="${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.submit"

# ── Process agent-submitted IPs before scanning ──
if [ -f "$SUBMIT_FILE" ]; then
  SUBMIT_RAW=$(grep -v '^#' "$SUBMIT_FILE" 2>/dev/null | grep -v '^[[:space:]]*$' || true)
  if [ -n "$SUBMIT_RAW" ]; then
    VALID_IPS=$(echo "$SUBMIT_RAW" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | \
      awk -F. '{if($1<=255&&$2<=255&&$3<=255&&$4<=255)print}' | \
      grep -vE '^(127\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|0\.|169\.254\.|224\.|240\.)' || true)
    NEW_FROM_SUBMIT=""
    while IFS= read -r ip; do
      [ -z "$ip" ] && continue
      if ! grep -qF "$ip" "${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.add" 2>/dev/null; then
        NEW_FROM_SUBMIT+="${ip}"$'\n'
      fi
    done <<< "$VALID_IPS"
    SUBMIT_COUNT=$(echo "$NEW_FROM_SUBMIT" | grep -c '[0-9]' 2>/dev/null || true)
    SUBMIT_COUNT=$((SUBMIT_COUNT + 0))
    if [ "$SUBMIT_COUNT" -gt 0 ]; then
      echo "$NEW_FROM_SUBMIT" >> "${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.add"
      NEW_IPS=true
      PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ✓ ${SUBMIT_COUNT} agent-submitted IPs merged from blocked_ips.submit"$'\n'
    fi
    : > "$SUBMIT_FILE"
  fi
fi

# ── Platform-aware paths ──
# timeout: linux=timeout, mac=gtimeout (brew coreutils)
TIMEOUT_CMD=""
for cmd in timeout gtimeout; do
  if command -v "$cmd" &>/dev/null; then
    TIMEOUT_CMD="$cmd"
    break
  fi
done

# DEPLOY_SCRIPT: minimal — just deploy blocked IPs
FLEET_REPO="${FLEET_REPO:-${HOME}/steadfaste-fleet}"
FLEET_DEPLOY_HOME="${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}"
DEPLOY_SCRIPT=""
DEPLOY_BLOCKED="${FLEET_DEPLOY_HOME}/scripts/deploy-blocked-ips.sh"
if [ ! -x "$DEPLOY_BLOCKED" ]; then
  DEPLOY_BLOCKED="${FLEET_REPO}/ops/scripts/manage/deploy-blocked-ips.sh"
fi
if [ -x "$DEPLOY_BLOCKED" ]; then
  DEPLOY_SCRIPT="$DEPLOY_BLOCKED"
fi

# NGINX binary path (for existence check, not execution)
NGINX_BIN=""
for path in /usr/sbin/nginx /usr/local/bin/nginx /opt/homebrew/bin/nginx; do
  if [ -x "$path" ]; then
    NGINX_BIN="$path"
    break
  fi
done

# fail2ban binary check (is it installed at all?)
F2B_INSTALLED=false
command -v fail2ban-client &>/dev/null && F2B_INSTALLED=true

mkdir -p "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/state" "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/logs"

log()  { echo "[$(ts) nginx-threat-pipeline] $*" >&2; }
error(){ echo "[$(ts) nginx-threat-pipeline] ✗ $*" >&2; }

PIPELINE_OUTPUT=""
NEW_IPS=false

# ── Step 1: Scan nginx logs ──
log "── Step 1: Scan logs ──"
if [ -x "$SCANNER" ]; then
  if [ -n "$TIMEOUT_CMD" ]; then
    SCANNER_OUTPUT=$($TIMEOUT_CMD 12 bash "$SCANNER" 2>&1) || true
    RC=$?
    if [ "$RC" -eq 124 ]; then
      error "Scanner timed out after 12s — ABORTING"
      exit 1
    elif [ "$RC" -ne 0 ]; then
      error "Scanner failed with exit code ${RC} — ABORTING"
      exit 1
    fi
  else
    SCANNER_OUTPUT=$(bash "$SCANNER" 2>&1) || true
  fi
  if echo "$SCANNER_OUTPUT" | grep -q "Found.*new suspect IPs\|+ Blocked:"; then
    NEW_IPS=true; PIPELINE_OUTPUT+="${SCANNER_OUTPUT}"$'\n'
  fi
else
  error "Scanner not found at ${SCANNER} — ABORTING (security pipeline broken)"
  exit 1
fi

# ── Step 2: Collect fail2ban bans ──
# (2026-12-08 incident fix) Ban collection is a SHARED library
# (fleet_security_lib.py), the same one the scanner and classifier use:
#   - only real `NOTICE [<jail>] Ban <ip>` lines count (Unban / Restore Ban
#     no longer match — the old `grep -i "Ban"` was the root cause of
#     permanent blocks from temporary bans)
#   - a permanent block requires a botsearch-jail ban OR >= 3 distinct-day
#     bans (configurable via FLEET_MIN_DISTINCT_DAYS)
#   - legitimate users are exempt: allow-listed IPs (exact + CIDR, parsed by
#     the one shared parser), IPs with successful sshd logins in auth.log,
#     and IPs with authenticated-looking traffic in the app access logs
log "── Step 2: Collect fail2ban bans ──"
F2B_LOG=""
# Only check for logs if fail2ban is actually installed
if $F2B_INSTALLED; then
  [ -f "/var/log/fail2ban.log" ]            && F2B_LOG="/var/log/fail2ban.log"
  [ -f "/opt/homebrew/var/log/fail2ban.log" ] && F2B_LOG="/opt/homebrew/var/log/fail2ban.log"
  [ -f "/usr/local/var/log/fail2ban.log" ]   && F2B_LOG="/usr/local/var/log/fail2ban.log"
fi

# Resolve the shared security library (repo tree or deployed tree).
SECLIB=""
for cand in \
    "${FLEET_REPO}/ops/scripts/manage/fleet_security_lib.py" \
    "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/fleet_security_lib.py" \
    "$(dirname "${BASH_SOURCE[0]}")/fleet_security_lib.py"; do
  if [ -f "$cand" ]; then SECLIB="$cand"; break; fi
done

if [ -n "$F2B_LOG" ] && [ -n "$SECLIB" ]; then
  # Collect ban-candidate IPs from the retained fail2ban logs (plain + .gz),
  # applying the distinct-day / botsearch rules AND the legitimate-user
  # exemption in one shared place.
  F2B_LOGS=("$F2B_LOG")
  [ -f "${F2B_LOG}.1" ] && F2B_LOGS+=("${F2B_LOG}.1")
  for gz in "${F2B_LOG}".*.gz; do
    [ -f "$gz" ] && F2B_LOGS+=("$gz")
  done
  LOG_ARGS=()
  for f in "${F2B_LOGS[@]}"; do LOG_ARGS+=(--log "$f"); done
  MIN_DAYS="${FLEET_MIN_DISTINCT_DAYS:-3}"
  BOT_JAILS="${FLEET_BOTSEARCH_JAILS:-hermes-botsearch}"
  BOT_ARGS=()
  for j in $BOT_JAILS; do BOT_ARGS+=(--botsearch-jail "$j"); done

  # Collect ban candidates. A library failure or timeout is FATAL: silently
  # continuing with an empty result would mean "no bans this tick" — the
  # exact silent-degradation class that caused the 2026-12-08 incident.
  # (The env var FLEET_MIN_DISTINCT_DAYS is the SINGLE knob: the pipeline
  # passes it as --min-distinct-days, which the library applies directly —
  # no separate library default to drift.)
  if [ -n "$TIMEOUT_CMD" ]; then
    if ! F2B_TIMEOUT_RESULT=$($TIMEOUT_CMD 20 python3 "$SECLIB" ban-candidates \
      "${LOG_ARGS[@]}" --min-distinct-days "$MIN_DAYS" "${BOT_ARGS[@]}" \
      --allow-file "${ALLOW_MANUAL:-/etc/nginx/allow-ips-manual.conf}" \
      --auth-log /var/log/auth.log \
      --access-log /var/log/nginx/access.log \
      --access-log /var/log/nginx/app2-access.log 2>&1); then
      RC=$?
      # error() logs; the `exit 1` on the next line is the actual abort —
      # without it the pipeline would continue with an empty ban list.
      if [ "$RC" -eq 124 ]; then
        error "ban collection timed out after 20s — ABORTING"
      else
        error "ban collection failed (rc=${RC}) — ABORTING to avoid silent no-block"
      fi
      exit 1
    fi
  else
    if ! F2B_TIMEOUT_RESULT=$(python3 "$SECLIB" ban-candidates \
      "${LOG_ARGS[@]}" --min-distinct-days "$MIN_DAYS" "${BOT_ARGS[@]}" \
      --allow-file "${ALLOW_MANUAL:-/etc/nginx/allow-ips-manual.conf}" \
      --auth-log /var/log/auth.log \
      --access-log /var/log/nginx/access.log \
      --access-log /var/log/nginx/app2-access.log 2>&1); then
      RC=$?
      error "ban collection failed (rc=${RC}) — ABORTING to avoid silent no-block"
      exit 1
    fi
  fi
  NEW_F2B_IPS="$F2B_TIMEOUT_RESULT"

  # Validate all extracted IPs — reject garbage from fail2ban log parsing
  # Only lines matching IPv4 format (4 dot-separated octets, each 0-255) pass
  # Also reject RFC 1918 private ranges (10.x, 172.16-31.x, 192.168.x) and loopback (127.x)
  # (belt-and-braces — the library already filters these)
  NEW_F2B_IPS=$(echo "$F2B_TIMEOUT_RESULT" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | \
    awk -F. '{if($1<=255&&$2<=255&&$3<=255&&$4<=255)print}' | \
    grep -vE '^(127\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|0\.|169\.254\.|224\.|240\.)' || true)

  # ── Allow-list guard (2026-08-13) ──
  # Mirror of the scanner's guard: fail2ban can transiently ban a legit
  # office/VPN IP (shared egress NAT), and without this check the pipeline
  # re-appends it to blocked_ips.add — the pollution loop that re-captured
  # allow-listed office IPs after the 2026-08-08 fix (re-added
  # 08-10..08-12; real addresses live only in /etc/nginx/allow-ips-manual.conf).
  # The allow-list always wins. The library already applies this exemption,
  # but keep the local guard for defence in depth (a manual allow edit that
  # lands between the library read and the append here is caught).
  ALLOW_MANUAL="${ALLOW_MANUAL:-/etc/nginx/allow-ips-manual.conf}"
  ALLOWED_IPS=()
  if [ -n "$SECLIB" ]; then
    ALLOWED_IPS=($(python3 "$SECLIB" allow-entries --allow-file "$ALLOW_MANUAL"))
  elif [ -f "$ALLOW_MANUAL" ]; then
    while IFS= read -r line; do
      line="$(echo "$line" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
      [ -z "$line" ] && continue
      case "$line" in
        \#*) continue ;;
        allow*) ALLOWED_IPS+=("$(echo "$line" | sed -E 's/^allow[[:space:]]+//; s/;.*$//')") ;;
      esac
    done < "$ALLOW_MANUAL"
  fi
  _is_allowed_ip() {
    local ip="$1" entry
    for entry in "${ALLOWED_IPS[@]:-}"; do
      [ -z "$entry" ] && continue
      if [[ "$entry" == */* ]]; then
        if python3 -c "import ipaddress,sys; sys.exit(0 if ipaddress.ip_address('$ip') in ipaddress.ip_network('$entry', strict=False) else 1)" 2>/dev/null; then
          return 0
        fi
      elif [ "$entry" = "$ip" ]; then
        return 0
      fi
    done
    return 1
  }
  if [ -n "$NEW_F2B_IPS" ]; then
    FILTERED_F2B=""
    while IFS= read -r ip; do
      [ -z "$ip" ] && continue
      if _is_allowed_ip "$ip"; then
        log "  ⏭ Skipped (allow-listed): ${ip}"
        continue
      fi
      FILTERED_F2B+="${ip}"$'\n'
    done <<< "$NEW_F2B_IPS"
    NEW_F2B_IPS="$FILTERED_F2B"
  fi

  F2B_COUNT=$(echo "$NEW_F2B_IPS" | grep -c '[0-9]' 2>/dev/null || true)
  F2B_COUNT=$((F2B_COUNT + 0))
  if [ "$F2B_COUNT" -gt 0 ]; then
    NEW_IPS=true
    log "  ${F2B_COUNT} new fail2ban-banned IPs"
    # Ensure directory exists before appending
    mkdir -p "${FLEET_REPO}/ops/install/deploy/nginx"
    echo "$NEW_F2B_IPS" >> "${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.add"
  fi
elif $F2B_INSTALLED; then
  log "  fail2ban installed but no log file found — skipping"
else
  log "  fail2ban not installed — skipping"
fi

# ── Step 3: Deploy ──
log "── Step 3: Deploy ──"
if [ -z "$DEPLOY_SCRIPT" ]; then
  log "  install-nginx-full.sh not found on any platform path — skipping"
elif [ -z "$NGINX_BIN" ]; then
  log "  nginx not found — skipping deploy"
elif $NEW_IPS; then
  if ! bash "$DEPLOY_SCRIPT" 2>&1; then
    error "Blocked IPs deploy failed — see above"
  else
    log "  ✓ Blocked IPs deployed"
  fi
else
  log "  No new IPs — skipping"
fi

# ── Step 3b: Sync fail2ban ignoreip with the manual allowlist ──
# (2026-12-08 incident fix) The nginx allowlist and fail2ban ignoreip used to
# drift apart, so fail2ban could ban an operator allow-listed IP and this
# pipeline then made the temporary ban permanent. Every tick regenerates the
# jail.d drop-in from allow-ips-manual.conf (via the shared parser) and
# reloads fail2ban. Needs root; without passwordless sudo it prints the exact
# commands and continues (fail2ban stays armed either way).
# The sync script (sync-allow-ips-to-fail2ban.sh) ships in the SAME change as
# this pipeline — registered in fleet-update.sh (register block,
# ops/scripts/fleet-update.sh ~line 749) and deployed beside this script — and
# the library CLI it drives (fleet_security_lib.py ignoreip-content /
# ban-candidates / allow-entries) is covered by the committed tests in
# tests/test_fleet_security_lib.py.
log "── Step 3b: Sync fail2ban ignoreip ──"
SYNC_SCRIPT=""
for cand in \
    "${FLEET_REPO}/ops/scripts/manage/sync-allow-ips-to-fail2ban.sh" \
    "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/sync-allow-ips-to-fail2ban.sh" \
    "$(dirname "${BASH_SOURCE[0]}")/sync-allow-ips-to-fail2ban.sh"; do
  if [ -x "$cand" ] || [ -f "$cand" ]; then SYNC_SCRIPT="$cand"; break; fi
done
if [ -n "$SYNC_SCRIPT" ]; then
  # The sync script prints operator commands and exits 2 when passwordless
  # sudo is unavailable — that outcome is logged as a WARNING (fail2ban
  # stays armed; the operator runs the printed commands), never swallowed.
  if bash "$SYNC_SCRIPT" 2>&1 | sed 's/^/    /'; then
    log "  ✓ fail2ban ignoreip synced"
  else
    SYNC_RC=${PIPESTATUS[0]}
    log "  ⚠ fail2ban ignoreip sync failed (rc=${SYNC_RC}) — operator commands printed above; fail2ban stays armed"
  fi
else
  log "  sync-allow-ips-to-fail2ban.sh not found — SKIPPING the ignoreip sync (nginx block deploy still runs; the operator should run fleet-update to install the sync script)"
fi

# ── Step 4: Commit & push ──
log "── Step 4: Commit ──"
if [ ! -d "$FLEET_REPO" ]; then
  error "fleet repo not found at ${FLEET_REPO} — skipping commit"
else
  cd "$FLEET_REPO"
  BLOCKED_FILE="${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.add"
  if [ ! -f "$BLOCKED_FILE" ]; then
    log "  No blocked_ips.add file — nothing to commit"
  elif ! git ls-files --error-unmatch ops/install/deploy/nginx/blocked_ips.add &>/dev/null; then
    log "  blocked_ips.add exists but is untracked — first-time commit"
    _create_pipe_marker
    git add ops/install/deploy/nginx/blocked_ips.add
    IP_COUNT=$(wc -l < "$BLOCKED_FILE" | tr -d ' ') || true
    git commit -m "auto: initial blocklist with ${IP_COUNT} IPs [pipeline]" 2>&1 || true
    if git diff --cached --quiet ops/install/deploy/nginx/blocked_ips.add 2>/dev/null; then
      PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ✓ Committed initial ${IP_COUNT} IPs to repo"$'\n'
    else
      log "  ⚠ Git commit failed for new file — may need manual add"
    fi
  elif git diff --quiet ops/install/deploy/nginx/blocked_ips.add 2>/dev/null \
     && git diff --cached --quiet ops/install/deploy/nginx/blocked_ips.add 2>/dev/null; then
    log "  No changes to commit"
  else
    _create_pipe_marker
    git add ops/install/deploy/nginx/blocked_ips.add
    IP_COUNT=$(git diff --cached --unified=0 ops/install/deploy/nginx/blocked_ips.add 2>/dev/null | \
      grep '^\+[0-9]' | grep -v '^+++' | wc -l) || true
    git commit -m "auto: block ${IP_COUNT} suspect IPs [pipeline]" 2>&1 || true
    # Check if commit succeeded (no staged changes = committed)
    if git diff --cached --quiet ops/install/deploy/nginx/blocked_ips.add 2>/dev/null; then
      PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ✓ Committed ${IP_COUNT} IPs to repo"$'\n'
    else
      log "  ⚠ Git commit failed — may need manual merge"
    fi

    log "── Step 5: Push ──"
    for push_attempt in 1 2; do
      if [ -n "$TIMEOUT_CMD" ]; then
        if $TIMEOUT_CMD 10 git push origin main 2>&1; then
          PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ✓ Pushed to origin"$'\n'
          break
        else
          PUSH_EXIT=$?
          if [ $push_attempt -eq 1 ]; then
            [ $PUSH_EXIT -eq 128 ] && log "  ⚠ Remote ahead — pulling and retrying" || log "  ⚠ Push failed (code $PUSH_EXIT) — pulling and retrying"
            $TIMEOUT_CMD 15 git pull --rebase origin main 2>&1 || true
            # If rebase created a conflict, abort to leave repo clean for next cycle
            if git rebase --show-current &>/dev/null 2>&1; then
              log "  ⚠ Rebase conflict — aborting to leave repo clean"
              git rebase --abort 2>/dev/null || true
              PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ⚠ Push blocked by remote conflict — will retry next cycle"$'\n'
            fi
          else
            # Check for leftover rebase conflict (in case the first attempt's abort also failed)
            if git rebase --show-current &>/dev/null 2>&1; then
              git rebase --abort 2>/dev/null || true
            fi
            PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ⚠ Push failed after retry"$'\n'
          fi
        fi
      else
        if git push origin main 2>&1; then
          PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ✓ Pushed to origin"$'\n'
          break
        else
          PUSH_EXIT=$?
          if [ $push_attempt -eq 1 ]; then
            log "  ⚠ Push failed (code $PUSH_EXIT) — pulling and retrying"
            git pull --rebase origin main 2>&1 || true
            # If rebase created a conflict, abort to leave repo clean for next cycle
            if git rebase --show-current &>/dev/null 2>&1; then
              log "  ⚠ Rebase conflict — aborting to leave repo clean"
              git rebase --abort 2>/dev/null || true
              PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ⚠ Push blocked by remote conflict — will retry next cycle"$'\n'
            fi
          else
            # Check for leftover rebase conflict (in case the first attempt's abort also failed)
            if git rebase --show-current &>/dev/null 2>&1; then
              git rebase --abort 2>/dev/null || true
            fi
            PIPELINE_OUTPUT+="[$(ts) nginx-threat-pipeline] ⚠ Push failed after retry"$'\n'
          fi
        fi
      fi
    done
  fi
fi

# ── Save state ──
date -u +"%Y-%m-%dT%H:%M:%SZ" > "${HOME}/.steadfaste-fleet/state/nginx-threat-pipeline-lastrun"

# ── Output (never silent — security exception) ──
TS=$(ts)
echo "[$TS nginx-threat-pipeline] ━━━ Threat Pipeline — ${TS} ━━━"
if $NEW_IPS; then
  # Extract IPs from pipeline output and show compact list
  ALL_IPS=$(printf '%s' "$PIPELINE_OUTPUT" | grep -oP '\+ Blocked: \K[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' || true)
  TOTAL_IP=$(echo "$ALL_IPS" | grep -c '[0-9]' 2>/dev/null || echo 0)
  TOTAL_IP=$((TOTAL_IP + 0))
  if [ "$TOTAL_IP" -gt 0 ]; then
    FIRST=$(echo "$ALL_IPS" | head -10 | tr '\n' ' ')
    COMPACT="${FIRST}"
    if [ "$TOTAL_IP" -gt 10 ]; then
      EXTRA=$((TOTAL_IP - 10))
      COMPACT="${FIRST}… and ${EXTRA} more"
    fi
    echo "  Blocked: $COMPACT"
  fi
  # Show deploys / commits but skip raw IP lines
  echo "$PIPELINE_OUTPUT" | grep -v '  + Blocked:' | grep -v '^ *$'
else
  echo "  ✓ No new threats found — pipeline healthy"
fi
echo "[$TS nginx-threat-pipeline] ━━━ Complete ━━━"
