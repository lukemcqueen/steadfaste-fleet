#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  fleet-dogfood — permanent dogfood gate after commit/push
#
#  Runs the full dogfood cycle: pull latest → deploy → doctor →
#  verify clean. The dogfood directive (2026-08-04/05): a change is
#  not done until tested end-to-end from the deployed path. This
#  script makes that a one-command ritual — run it after any
#  commit/push that touches shared code.
#
#  Usage:
#    fleet-dogfood.sh            # full cycle (default)
#    fleet-dogfood.sh --quiet    # doctor output compact
#    fleet-dogfood.sh --doctor-only  # skip pull/deploy, just verify
#    fleet-dogfood.sh --force    # fleet-update --force-all
#    fleet-dogfood.sh --deploy-tip=<sha>  # deploy the exact tip selected by Fleet landing
#
#  Exit 0 = deployed state verified clean (doctor no FAIL).
#  Exit 1 = something failed; fix before claiming done.
# ─────────────────────────────────────────────────────────────
set -uo pipefail

# One brace group, closed on the last line: bash reads ALL of this file before it runs any
# of it. Read line by line, a script that is replaced while it runs carries on at its old
# byte offset in the new text (2026-12-24: the deploy step replaced this file under a
# running dogfood, which then died on a syntax error). fleet-update.sh no longer writes
# deployed files in place; this covers any other writer. Every path below ends in `exit`.
# Proof: tests/test_deploy_run_guard.py.
{

REPO="${HOME}/steadfaste-fleet"

# Heavy-job slot (operator 2026-12-18): a dogfood run is minutes of deploy + doctor + tests on a dev host shared by
# many agents, so it takes the host's one deploy slot first (lib/heavy-slot.py: queues in turn with no time limit,
# runs at low priority, is stopped after an hour). Test runs use other lanes, so a dogfood never waits behind a test
# run nor the reverse. Re-exec once under the slot; the marker keeps nested pytest from taking a second.
_HS="${REPO}/ops/scripts/lib/heavy-slot.py"
[[ -f "$_HS" ]] || _HS="${HOME}/.steadfaste-fleet/scripts/lib/heavy-slot.py"
if [[ -f "$_HS" ]] && command -v python3 >/dev/null 2>&1; then
  # `held` is true only when an ancestor really holds a slot (marker = slot path + live pid + locked file), so a
  # forged or inherited variable cannot skip the limit.
  if ! python3 "$_HS" held; then
    exec python3 "$_HS" run --lane deploy --label dogfood -- bash "$0" "$@"
  fi
else
  echo "⚠️  heavy-slot.py not found: running dogfood without the host-wide slot limit" >&2
fi
UPDATE="${REPO}/ops/scripts/fleet-update.sh"
DOCTOR="${REPO}/ops/scripts/manage/fleet-doctor.py"
QUIET=""
FORCE=""
DOCTOR_ONLY=""
DEPLOY_TIP=""
DEPLOY_SOURCE=""

# Orchestrator scope (Luke correction 2026-08-05): dogfood verifies the
# deployed steadfaste-fleet state end-to-end — that is an orchestrator's
# (moses/esther) job. Non-orchestrator hosts get a clear message instead.
_detect_orch() {
  local _host _home _user
  _host=$(hostname -s 2>/dev/null || echo "unknown")
  _user=$(id -un 2>/dev/null || echo "$USER")
  _home=$(getent passwd "$_user" 2>/dev/null | cut -d: -f6)
  _home="${_home:-$HOME}"
  case "$_host" in
    moses|esther)
      [[ "$_home" == "/home/$_host" ]] && return 0
      ;;
  esac
  return 1
}

# A full fleet-committer may change what the deploy installs, and pre-push-pull
# requires them to dogfood, so they must be able to. Same function as the hook's.
FLEET_REPO_TOP="$REPO"
_is_full_fleet_committer() {
  local _home _row _rhome _rtok _committers _user
  _user=$(id -un 2>/dev/null || echo "$USER")
  _home=$(getent passwd "$_user" 2>/dev/null | cut -d: -f6)
  _home="${_home:-$HOME}"
  [[ -z "$_home" ]] && return 1
  _committers=$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR git -C "$FLEET_REPO_TOP" show HEAD:docs/fleet-committers.txt 2>/dev/null || true)
  [[ -z "$_committers" ]] && return 1
  while IFS=$'\n' read -r _row || [[ -n "$_row" ]]; do
    [[ "$_row" =~ ^#.*$ || -z "$_row" ]] && continue
    _rhome="${_row%% *}"
    _rtok="${_row#* }"
    [[ "$_rtok" == "full" && "$_home" == "$_rhome" ]] && return 0
  done <<< "$_committers"
  return 1
}

if ! _detect_orch && ! _is_full_fleet_committer; then
  echo "❌  fleet-dogfood: orchestrators (moses/esther) and full fleet-committers only."
  echo "    Dogfood verifies the deployed steadfaste-fleet state; this host"
  echo "    may not run the full deploy/verify cycle."
  exit 1
fi

# Landing uses the same authorization before restoring a pre-pin revision.
if [[ "$#" == 1 && "$1" == "--authorize-only" ]]; then
  exit 0
fi

for arg in "$@"; do
  case "$arg" in
    --quiet) QUIET=1 ;;
    --force) FORCE="--force-all" ;;
    --doctor-only) DOCTOR_ONLY=1 ;;
    --deploy-tip=*)
      DEPLOY_TIP="${arg#*=}"
      if [[ ! "$DEPLOY_TIP" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
        echo "fleet-dogfood: --deploy-tip requires a full commit SHA" >&2
        exit 2
      fi ;;
    *) echo "unknown arg: $arg (use --quiet / --force / --doctor-only / --deploy-tip=<sha>)"; exit 2 ;;
  esac
done
if [[ -n "$DEPLOY_TIP" && -n "$DOCTOR_ONLY" ]]; then
  echo "fleet-dogfood: --deploy-tip requires deployment" >&2
  exit 2
fi

[[ -f "$DOCTOR" ]] || { echo "❌ doctor not found at $DOCTOR"; exit 1; }

echo "━━━ fleet-dogfood ━━━"
_TOT0=$SECONDS

# ── Run record and time limit (operator 2026-12-24) ──────────
# A run took 1,313 s and nothing said so. Every run now leaves its start, each phase and
# its end (exit code, total seconds) in dogfood-runs.jsonl, says on stderr when it passes
# its limit and which phase it is in, and says so again at the end. The limit never stops
# a run (a half-finished deploy is worse than a slow one; heavy-slot.py stops a deploy at
# its lane cap). fleet-doctor's "Deploy run time" check reads the record, so a slow run,
# and one that started and never finished, are reported by the next doctor run on its own.
# Time spent queued for the deploy slot is not counted: that is heavy-slot's ledger.
# Limit: 900 s; runs on this host took 437-652 s when the bad one took 1,313 s.
# Two runs at once: the deploy lane allows one; without it each event is still one short
# appended line carrying its run id, and the reader groups by that id.
_RUNS="${HOME}/.steadfaste-fleet/state/dogfood-runs.jsonl"
_LIMIT="${FLEET_DOGFOOD_LIMIT_S:-900}"
[[ "$_LIMIT" =~ ^[0-9]+$ ]] || _LIMIT=900
_LIMIT=$((10#$_LIMIT))               # "0900" is 900, not a bad octal number and not bad JSON
_MODE="$([[ -z "$DOCTOR_ONLY" ]] && echo full || echo doctor-only)"
_RUN_ID="$(date +%s)-$$"
_PHASE="start"
_WATCH_PID=""
_run_ev() {
  printf '{"run":"%s","t":%s,"pid":%s,"limit":%s,"mode":"%s",%s}\n' \
    "$_RUN_ID" "$(date +%s)" "$$" "$_LIMIT" "$_MODE" "$1" >> "$_RUNS" 2>/dev/null
}
_phase() { _PHASE="$1"; _run_ev "\"ev\":\"phase\",\"name\":\"$1\""; }
_dogfood_finish() {
  local _rc="$1" _tot=$((SECONDS - _TOT0))
  [[ -n "$_WATCH_PID" ]] && kill "$_WATCH_PID" 2>/dev/null
  _WATCH_PID=""
  _run_ev "\"ev\":\"end\",\"rc\":${_rc},\"total\":${_tot}"
  if (( _tot > _LIMIT )); then
    echo "⏱  SLOW: this dogfood run took ${_tot}s (limit ${_LIMIT}s; last phase: ${_PHASE})." \
         "fleet-doctor reports it under 'Deploy run time'; phase times: ${_RUNS/$HOME/~}"
  fi
}
mkdir -p "$(dirname "$_RUNS")" 2>/dev/null || true
# A full run writes about 36 lines (start, 3 phases, some 31 deploy steps, end): keep 55+ runs.
if [[ -f "$_RUNS" ]] && (( $(wc -l < "$_RUNS") > 4000 )); then
  tail -n 2000 "$_RUNS" > "${_RUNS}.tmp.$$" 2>/dev/null && mv -f "${_RUNS}.tmp.$$" "$_RUNS"
fi
_run_ev '"ev":"start"' \
  || echo "⚠️  this run cannot be recorded in ${_RUNS/$HOME/~} — fleet-doctor's 'Deploy run time' will not see it" >&2
trap '_dogfood_finish $?' EXIT
# The notice while it runs. It stops with this script: on TERM from _dogfood_finish, and on
# its own once this script's pid is gone (a killed run must not leave it talking).
(
  _sp=""
  trap '[[ -n "$_sp" ]] && kill "$_sp" 2>/dev/null; exit 0' TERM
  _nap=$_LIMIT
  while :; do
    sleep "$_nap" &
    _sp=$!
    wait "$_sp"
    kill -0 $$ 2>/dev/null || exit 0
    # The newest phase or deploy-step line of this run: "deploy" or "deploy, step: skill sync".
    _now=$(grep -F "\"run\":\"${_RUN_ID}\"" "$_RUNS" 2>/dev/null | grep -E '"ev":"(phase|step)"' | tail -1 \
             | sed -e 's/.*"ev":"step","name":"\([^"]*\)".*/deploy, step: \1/' \
                   -e 's/.*"ev":"phase","name":"\([^"]*\)".*/\1/')
    echo "⏱  dogfood has run $((SECONDS - _TOT0))s — over its ${_LIMIT}s limit, now in: ${_now:-start}." \
         "It is not stopped. What else is running: python3 ~/.steadfaste-fleet/scripts/lib/heavy-slot.py status" >&2
    _nap=300
  done
) >/dev/null &
_WATCH_PID=$!

# Capture the current governance session's task_id BEFORE deploy: the
# deploy step (fleet-update.sh) purges governance locks (known
# side-effect), which would make THIS session's own cycle look "leaked"
# to the doctor (no active lock → FAIL). Record it so the verify step
# can exempt exactly this task — other leaked cycles still fail.
# Only the CALLER's own lock: another session's open task is never excused.
DOGFOOD_OWN_TASK=$(python3 "${REPO}/ops/scripts/reflexion-check.py" --own-task 2>/dev/null || true)
if [[ -n "$DOGFOOD_OWN_TASK" ]]; then
  echo "  (running under governance task: ${DOGFOOD_OWN_TASK} — its cycle is scored at end_change)"
fi

if [[ -z "$DOCTOR_ONLY" ]]; then
  # 1. Pull latest (rebase) — never diagnose without the newest source.
  #    Resolve the remote's DEFAULT branch (not hardcoded 'main'): after the
  #    2026-08-24 PII history rewrite the default is pii-clean-history, and
  #    hardcoding 'main' pulls the stale pre-rewrite history, re-triggering a
  #    stuck interactive rebase (unmerged files) that breaks the deploy sync.
  echo "▶ 1/4 pull latest"
  _phase pull
  _P0=$SECONDS
  _DEFAULT_BRANCH=$(git -C "$REPO" symbolic-ref refs/remotes/origin/HEAD 2>/dev/null | sed 's#refs/remotes/origin/##' || echo "main")
  # ── Fail-closed relock (Luke 2026-10-02) ──
  # This script runs the deploy, which unlocks the immutable enforcement files.
  # fleet-update.sh relocks via its own EXIT trap now, but the mandated
  # pre-push gate must not depend on a CHILD script's trap for a security
  # property: if this script dies between the unlock and the deploy, the gate is
  # left tamperable. Belt and braces — relock on OUR exit too. `lock` is
  # idempotent, so a run that never unlocked is a harmless no-op.
  _dogfood_relock() {
    local _rc=$?
    if [[ -n "$DEPLOY_SOURCE" ]]; then
      git -C "$REPO" worktree remove --force "$DEPLOY_SOURCE" 2>/dev/null || rmdir "$DEPLOY_SOURCE" 2>/dev/null || true
    fi
    _dogfood_finish "$_rc"
    bash -c 'hermes-plugin-lock lock 2>/dev/null || sudo -n hermes-plugin-lock lock' >/dev/null 2>&1 || true
    if [[ $_rc -ne 0 ]]; then
      echo "   (relock ran on a failed exit rc=$_rc — enforcement files re-secured)"
    fi
  }
  trap _dogfood_relock EXIT

  # ── Pull must never damage local work (Luke 2026-10-02) ──
  # `git pull --rebase` with unpushed commits, or a conflicted rebase, leaves
  # the repo mid-rebase and MOVES HEAD TO ORIGIN — dropping the local commits.
  # That happened: two unpushed commits were orphaned and were recoverable only
  # from the reflog. The local work IS what this gate is about to verify, so do
  # not rebase over it: refuse when anything local exists, and abort a failed
  # rebase rather than walking away from it.
  _pull_log="${TMPDIR:-/tmp}/fleet-dogfood-pull.log"
  if [[ -n "$DEPLOY_TIP" ]]; then
    if [[ "$(git -C "$REPO" symbolic-ref --quiet --short HEAD)" != main ]] ||
       ! _tree_status=$(git -C "$REPO" status --porcelain) || [[ -n "$_tree_status" ]]; then
      echo "fleet-dogfood: pinned deployment requires a clean main checkout" >&2
      exit 1
    fi
    if ! git -C "$REPO" merge-base --is-ancestor "$DEPLOY_TIP" refs/remotes/origin/main ||
       ! git -C "$REPO" merge --ff-only "$DEPLOY_TIP" ||
       [[ "$(git -C "$REPO" rev-parse HEAD)" != "$DEPLOY_TIP" ]] ||
       ! _tree_status=$(git -C "$REPO" status --porcelain) || [[ -n "$_tree_status" ]]; then
      echo "fleet-dogfood: could not prepare the exact landing tip $DEPLOY_TIP" >&2
      exit 1
    fi
    DEPLOY_SOURCE=$(mktemp -d "${TMPDIR:-/tmp}/fleet-dogfood-source.XXXXXX") || exit 1
    if ! git -C "$REPO" worktree add --quiet --detach "$DEPLOY_SOURCE" "$DEPLOY_TIP"; then
      echo "fleet-dogfood: could not isolate deployment source at $DEPLOY_TIP" >&2
      exit 1
    fi
    UPDATE="$DEPLOY_SOURCE/ops/scripts/fleet-update.sh"
    DOCTOR="$DEPLOY_SOURCE/ops/scripts/manage/fleet-doctor.py"
    if [[ ! -f "$DOCTOR" ]] || ! grep -Fqx '# fleet-pinned-deploy-v1' "$UPDATE"; then
      echo "fleet-dogfood: $DEPLOY_TIP does not support pinned deployment"
      exit 1
    fi
    export FLEET_REPO="$REPO"
  else
    (cd "$REPO" && {
      if [[ -n "$(git log --oneline "origin/${_DEFAULT_BRANCH}..HEAD" 2>/dev/null)" ]]; then
        echo "   (unpushed local commits present — skipping pull; local work is what we verify)"
      elif [[ -n "$(git status --porcelain 2>/dev/null)" ]]; then
        echo "   (working tree has changes — skipping pull)"
      elif git pull --rebase --autostash origin "$_DEFAULT_BRANCH" >"$_pull_log" 2>&1; then
        sed 's/^/   /' "$_pull_log"
      else
        sed 's/^/   /' "$_pull_log"
        echo "   (pull failed — aborting the rebase so local commits are not left dangling)"
        git rebase --abort 2>/dev/null || true
      fi
    })
  fi

  echo "   ✓ pull: $((SECONDS - _P0))s"

  # 2. Deploy — sync deployed files to repo source
  if [[ -f "$UPDATE" ]]; then
    echo "▶ 2/4 deploy"
    _phase deploy
    _P0=$SECONDS
    # The deploy writes the start of each of its steps into this run's record (see _step
    # in fleet-update.sh), so the record says where inside the deploy the time went.
    _deploy_args=()
    if [[ -n "$FORCE" ]]; then _deploy_args+=("$FORCE"); fi
    if [[ -n "$DEPLOY_TIP" ]]; then _deploy_args+=("--pinned-tip=$DEPLOY_TIP"); fi
    if ! FLEET_DOGFOOD_RUNS="$_RUNS" FLEET_DOGFOOD_RUN_ID="$_RUN_ID" \
      bash "$UPDATE" ${_deploy_args[@]+"${_deploy_args[@]}"} 2>&1 | awk '{ print "   " $0; fflush() }'; then
      exit 1
    fi
    echo "   ✓ deploy: $((SECONDS - _P0))s"
  else
    [[ -z "$DEPLOY_TIP" ]] || { echo "fleet-dogfood: update script not found at $UPDATE" >&2; exit 1; }
    echo "⚠️  update script not found — skipping deploy (doctor-only state)"
  fi
else
  echo "▶ 1/2 doctor-only mode (skipping pull/deploy)"
fi

# 3. Doctor — full state verification
echo "▶ $([ -z "$DOCTOR_ONLY" ] && echo 3/4 || echo 2/2) doctor"
_phase doctor
_DOCTOR0=$SECONDS
if [[ -n "$QUIET" ]]; then
  DOCTOR_OUT=$(cd "$(dirname "$DOCTOR")" && python3 "$(basename "$DOCTOR")" --quiet 2>&1)
else
  DOCTOR_OUT=$(cd "$(dirname "$DOCTOR")" && python3 "$(basename "$DOCTOR")" 2>&1)
fi
echo "$DOCTOR_OUT" | sed 's/^/   /'
echo "   ✓ doctor: $((SECONDS - _DOCTOR0))s"

# 4. Verify — FAIL means the dogfood cycle failed. A real failure is any
#    ❌ check line that is NOT the "Overall: FAILING" summary line.
#    Match on the ❌ marker, not the word "FAIL" — "Overall: FAILING"
#    would false-positive. NOTE: PENDING cycles are NOT broadly excluded —
#    the doctor FAILs only on cycles from finished tasks (no active lock).
#    BUT the deploy step purged this session's own lock, so if the doctor
#    flags exactly DOGFOOD_OWN_TASK's cycle, that is THIS run's cycle being
#    scored at end_change — exempt it. Other leaked cycles still fail.
#    (2026-08-05.)
_DOGFOOD_FAILS=$(echo "$DOCTOR_OUT" | grep -E '^ *❌' | grep -vcE 'Overall: FAILING|\[host service — does not block a push\]' || true)
if [[ -n "$DOGFOOD_OWN_TASK" ]]; then
  _OWN_CYCLES=$(echo "$DOCTOR_OUT" | grep -cE "❌.*${DOGFOOD_OWN_TASK}" || true)
  if [[ "${_OWN_CYCLES:-0}" -gt 0 ]]; then
    _DOGFOOD_FAILS=$((_DOGFOOD_FAILS - _OWN_CYCLES))
    echo "  (exempted ${_OWN_CYCLES} own-task cycle(s) — scored at end_change)"
  fi
fi
if [[ "${_DOGFOOD_FAILS:-0}" -gt 0 ]]; then
  echo ""
  echo "❌  DOGFOOD FAILED — deployed state does not verify clean."
  echo "    Fix the FAIL above, re-run fleet-dogfood.sh, then claim done."
  echo ""
  exit 1
fi

echo ""
echo "   (total dogfood: $((SECONDS - _TOT0))s — pull/deploy/doctor above)"
echo "✅  DOGFOOD PASSED — deployed state verified clean."
exit 0
}
