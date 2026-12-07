#!/usr/bin/env bash
# agent-ip-submission.sh — Process agent-submitted IPs into blocked_ips.add
#
# Agents (Gisu, Moses, Titus) write IPs to ops/install/deploy/nginx/blocked_ips.submit.
# This script validates, deduplicates, and merges them into blocked_ips.add,
# then clears the submit file. Silent when no submissions (watchdog pattern).
#
# Schedule: every 30 minutes via cron (no_agent: true).
set -euo pipefail

# Timezone-aware timestamp: honors HERMES_TIMEZONE (IANA), else system TZ.
ts() {
  if [[ -n "${HERMES_TIMEZONE:-}" ]]; then
    TZ="${HERMES_TIMEZONE}" date '+%Y-%m-%d %H:%M %Z'
  else
    date '+%Y-%m-%d %H:%M %Z'
  fi
}

# ── Sanctioned pipeline commits/pushes (2026-12-07) ─────────
# This script previously skipped the git hooks on commit (the no-verify
# flag) and forged a governance lock file in ~/.steadfaste-fleet/state so its
# push would pass pre-push. Both were bypasses and are gone. It now mirrors
# ops/scripts/manage/agent-nginx-threat-pipeline.sh:
#   • A FRESH MARKER (~/.steadfaste-fleet/state/.pipeline-commit, < 10 min),
#     written right before the commit, + allowlist-only staged files
#     (blocked_ips.add / blocked_ips.submit) makes the pre-commit hook
#     sanction the commit: session gates (reflexion/lock) are skipped, but
#     the append-only guard, adversarial scan, secret-leak scan and SCORING
#     still run. The marker is removed on EXIT.
#   • pre-push sanctions a push whose ENTIRE range is pipeline commits
#     ('auto: ... [pipeline]' subject AND only blocklist files touched), so
#     no governance lock is needed — and none is forged.
# No hook is skipped: a pipeline commit is a recorded, scored commit.
# (tests/test_agent_ip_submission_pipeline.py pins all of this.)
_PIPE_MARKER="${HOME}/.steadfaste-fleet/state/.pipeline-commit"
_create_pipe_marker() { mkdir -p "${HOME}/.steadfaste-fleet/state"; : > "$_PIPE_MARKER"; }
_remove_pipe_marker() { rm -f "$_PIPE_MARKER"; }
trap '_remove_pipe_marker' EXIT

FLEET_REPO="${FLEET_REPO:-${HOME}/steadfaste-fleet}"

# Fail-safe cleanup for an interrupted rebase (added 2026-10-18): a `git pull --rebase`
# that conflicts leaves the repository stopped mid-rebase, refusing every commit and push
# on the host until someone cleans it up by hand.
# shellcheck source=ops/scripts/lib/git-stalled-rebase.sh
source "$FLEET_REPO/ops/scripts/lib/git-stalled-rebase.sh"
SUBMIT_FILE="${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.submit"
ADD_FILE="${FLEET_REPO}/ops/install/deploy/nginx/blocked_ips.add"
NEW_IPS=false
PIPELINE_OUTPUT=""

log()  { echo "[$(ts)] agent-ip-submission: $*"; }
error(){ echo "[$(ts)] agent-ip-submission: ✗ $*"; }

# ── Guard: no submit file or empty ──
if [ ! -f "$SUBMIT_FILE" ]; then
  exit 0
fi

SUBMIT_RAW=$(grep -v '^#' "$SUBMIT_FILE" 2>/dev/null | grep -v '^[[:space:]]*$' || true)
if [ -z "$SUBMIT_RAW" ]; then
  exit 0
fi

# ── Validate IPv4 ──
VALID_IPS=$(echo "$SUBMIT_RAW" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | \
  awk -F. '{if($1<=255&&$2<=255&&$3<=255&&$4<=255)print}' || true)

SUBMIT_COUNT=$(echo "$VALID_IPS" | grep -c '[0-9]' 2>/dev/null || true)
SUBMIT_COUNT=$((SUBMIT_COUNT + 0))

if [ "$SUBMIT_COUNT" -eq 0 ]; then
  # Silent no-op: nothing valid to process
  : > "$SUBMIT_FILE"
  exit 0
fi

log "── Agent IP Submission Processor ──"

# ── Deduplicate against blocked_ips.add ──
NEW_ENTRIES=""
while IFS= read -r ip; do
  [ -z "$ip" ] && continue
  # Whole-line match: a substring match (-F alone) treated 1.2.3.4 as already listed when
  # 11.2.3.45 was, so that IP was never blocked.
  if ! grep -qxF "$ip" "$ADD_FILE" 2>/dev/null; then
    NEW_ENTRIES+="${ip}"$'\n'
  fi
done <<< "$VALID_IPS"

NEW_COUNT=$(echo "$NEW_ENTRIES" | grep -c '[0-9]' 2>/dev/null || true)
NEW_COUNT=$((NEW_COUNT + 0))

if [ "$NEW_COUNT" -eq 0 ]; then
  # Silent no-op: all already blocked
  : > "$SUBMIT_FILE"
  exit 0
fi

# ── Append new IPs to blocked_ips.add ──
# NEW_ENTRIES already ends in a newline; printf avoids the extra blank line echo added.
printf '%s' "$NEW_ENTRIES" >> "$ADD_FILE"
NEW_IPS=true
PIPELINE_OUTPUT+="  ✓ Added ${NEW_COUNT} agent-submitted IPs to blocked_ips.add"$'\n'

# ── Clear submit file ──
: > "$SUBMIT_FILE"
PIPELINE_OUTPUT+="  ✓ Cleared blocked_ips.submit"$'\n'

# ── Commit and push ──
cd "$FLEET_REPO"
if git diff --quiet ops/install/deploy/nginx/blocked_ips.add 2>/dev/null; then
  log "  No git changes (unexpected) — skipping commit"
else
  git add ops/install/deploy/nginx/blocked_ips.add ops/install/deploy/nginx/blocked_ips.submit 2>/dev/null || git add ops/install/deploy/nginx/blocked_ips.add
  _create_pipe_marker
  _COMMITTED=0
  if git commit -m "auto: block ${NEW_COUNT} agent-submitted IPs [pipeline]" 2>&1; then
    _COMMITTED=1
    PIPELINE_OUTPUT+="  ✓ Committed ${NEW_COUNT} IPs (pre-commit gates ran)"$'\n'
  else
    PIPELINE_OUTPUT+="  ❌ Commit refused by the pre-commit hook — see output above; not pushing"$'\n'
  fi
  _remove_pipe_marker

  # Push with retry — only when the commit above landed.
  if [ "$_COMMITTED" -ne 1 ]; then
    log "  ⚠ commit did not land — skipping push"
  else
    for push_attempt in 1 2; do
      if git push origin main 2>&1; then
        PIPELINE_OUTPUT+="  ✓ Pushed to origin"$'\n'
        break
      else
        PUSH_EXIT=$?
        if [ $push_attempt -eq 1 ]; then
          log "  ⚠ Push failed (code ${PUSH_EXIT}) — pulling and retrying"
          git pull --rebase origin main 2>&1 || true
          # The pull above can leave the rebase STOPPED (conflict/timeout) and the
          # `|| true` hides it. Capture the helper's OWN status explicitly: a piped
          # helper would report the pipe's status, so a failed abort would read as
          # success while the host stayed blocked.
          abort_out=$(abort_stalled_rebase 2>&1) && abort_rc=0 || abort_rc=$?
          if [ -n "$abort_out" ]; then
            printf '%s\n' "$abort_out" | while IFS= read -r line; do log "$line"; done
          fi
          if [ "$abort_rc" -ne 0 ]; then
            PIPELINE_OUTPUT+="  ❌ A rebase is stopped in ${FLEET_REPO} and could not be aborted — commits and pushes stay blocked until it is cleared by hand"$'\n'
            break
          fi
        else
          PIPELINE_OUTPUT+="  ⚠ Push failed after retry"$'\n'
        fi
      fi
    done
  fi
fi

# ── Deploy live if deploy-blocked-ips is available ──
DEPLOY_BLOCKED="${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/deploy-blocked-ips.sh"
if [ ! -x "$DEPLOY_BLOCKED" ]; then
  DEPLOY_BLOCKED="${FLEET_REPO}/ops/scripts/manage/deploy-blocked-ips.sh"
fi
if [ -x "$DEPLOY_BLOCKED" ]; then
  if bash "$DEPLOY_BLOCKED" 2>&1; then
    PIPELINE_OUTPUT+="  ✓ Deployed live via deploy-blocked-ips"$'\n'
  else
    log "  ⚠ Deploy failed — will be picked up by daily pipeline"
  fi
else
  log "  deploy-blocked-ips.sh not found — IPs will be deployed by daily threat-pipeline"
fi

# ── Output ──
echo ""
echo "━━━ Agent IP Submission — $(date '+%Y-%m-%d %H:%M:%S') ━━━"
echo "$PIPELINE_OUTPUT"
echo "━━━ Complete ━━━"
