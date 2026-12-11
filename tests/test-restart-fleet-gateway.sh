#!/usr/bin/env bash
# Regression test for the fleet-gateway restart routine and conditional
# launchd installation. The routine is extracted from the deploy script and
# exercised against stubs so no live service is touched.
# The test drives the function's THREE restart branches against stub
# launchctl/systemctl binaries (no real service is touched — Linux hosts have
# no launchctl, and a real systemctl restart would bounce a live daemon), and
# asserts the Darwin-guarded register() wiring structurally: the LaunchAgents
# install must sit INSIDE the Darwin+gateway.yaml guard, with the right unit
# label and restart command, plus the dispatch arm.
#
# RED proof (run these to see the test fail on a missing guard/install):
#   sed '/if \[\[ "$(uname -s)" == "Darwin" \]\]/,/^fi$/d' \
#       ops/scripts/fleet-update.sh > /tmp/fu-stripped.sh
#   FU_UPDATE_SH=/tmp/fu-stripped.sh bash tests/test-restart-fleet-gateway.sh
#   → the wiring checks FAIL (the Darwin block is gone).
#
# Run: bash tests/test-restart-fleet-gateway.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UPDATE_SH="${FU_UPDATE_SH:-${REPO}/ops/scripts/fleet-update.sh}"

PASS=0; FAIL=0
ok()  { PASS=$((PASS+1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL+1)); echo "FAIL: $1"; }

info()  { echo "INFO: $*"; }   # the function under test calls info()/warn()
warn()  { echo "WARN: $*"; }

SIM="$(mktemp -d /tmp/rfg-test.XXXXXX)"
trap 'rm -rf "$SIM"' EXIT

sed -n '/^restart_fleet_gateway()/,/^}/p' "$UPDATE_SH" > "$SIM/rfg.sh"
if [ ! -s "$SIM/rfg.sh" ]; then
  bad "extract restart_fleet_gateway() from ${UPDATE_SH} (empty block)"
  echo "━━━ restart-fleet-gateway test: ${PASS} pass, ${FAIL} fail ━━━"
  exit 1
fi

# ── Branch simulation ────────────────────────────────────────────────────────
run_branch() {
  local name="$1" lc_rc="$2" unload_rc="$3" load_rc="$4" reload_rc="$5" restart_rc="$6" unit_state="$7" plist_state="${8:-absent}" strict_plist="${9:-loose}"
  local log="$SIM/$name.log" case_dir="$SIM/$name"
  local home_dir="$case_dir/home"
  : > "$log"
  mkdir -p "$case_dir/bin" "$home_dir/.config/systemd/user" "$home_dir/Library/LaunchAgents"
  if [ "$unit_state" = present ]; then
    : > "$home_dir/.config/systemd/user/fleet-gateway.service"
  fi
  if [ "$plist_state" = present ]; then
    : > "$home_dir/Library/LaunchAgents/com.fleet.fleet-gateway.plist"
  fi
  cat > "$case_dir/bin/launchctl" <<EOF
#!/usr/bin/env bash
echo "launchctl \$*" >> "$log"
PLIST="\$HOME/Library/LaunchAgents/com.fleet.fleet-gateway.plist"
case "\$1" in
  list)   exit $lc_rc ;;
  unload|load)
    if [ "$strict_plist" = strict ] && [ ! -f "\$PLIST" ]; then
      echo "launchctl: \$1: no such file: \$PLIST" >> "$log"
      exit 1
    fi
    [ "\$1" = unload ] && exit $unload_rc
    exit $load_rc ;;
  *)      exit 0 ;;
esac
EOF
  cat > "$case_dir/bin/systemctl" <<EOF
#!/usr/bin/env bash
echo "systemctl \$*" >> "$log"
case "\$2" in
  daemon-reload) exit $reload_rc ;;
  restart)       exit $restart_rc ;;
  *)             exit 0 ;;
esac
EOF
  chmod +x "$case_dir/bin/launchctl" "$case_dir/bin/systemctl"
  ( export HOME="$case_dir/home"; export PATH="$case_dir/bin:/usr/bin:/bin"
    export FLEET_DEPLOY_HOME="$case_dir/home/.steadfaste-fleet"
    # Re-declare the PRODUCTION shell options explicitly (fleet-update.sh runs
    # set -euo pipefail at its top): the extracted function must be exercised
    # under exactly the semantics it ships with, so a failure path that would
    # abort under set -e is proven to warn-and-continue instead.
    set -euo pipefail
    source "$SIM/rfg.sh"
    restart_fleet_gateway ) > "$case_dir/out.txt" 2>&1
}

run_branch loaded 0 0 0 0 0 absent
if grep -q "^launchctl list com.fleet.fleet-gateway$" "$SIM/loaded.log" \
   && grep -q "^launchctl unload .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/loaded.log" \
   && grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/loaded.log" \
   && ! grep -q "^systemctl" "$SIM/loaded.log" \
   && grep -q "Restarting Fleet Gateway" "$SIM/loaded/out.txt" \
   && ! grep -q "reported a failure" "$SIM/loaded/out.txt"; then
  ok "launchd loaded → unload+load of the LaunchAgents plist"
else bad "launchd loaded → expected unload+load, got: $(cat "$SIM/loaded.log")"; fi

# Loaded job whose plist is absent from disk: the loaded branch must still
# unload+load (launchctl addresses the loaded job; the on-disk plist is only
# needed by the first-install branch, which is gated on list failure). This
# pins the branch-ordering intent: list success always takes the restart path.
run_branch loaded-noplist 0 0 0 0 0 absent
LNP_HOME="$SIM/loaded-noplist/home"
if grep -q "^launchctl unload .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/loaded-noplist.log" \
   && grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/loaded-noplist.log" \
   && ! grep -q "first install" "$SIM/loaded-noplist/out.txt" \
   && [ ! -f "$LNP_HOME/Library/LaunchAgents/com.fleet.fleet-gateway.plist" ]; then
  ok "launchd loaded with no plist on disk → unload+load still runs (loaded branch does not gate on the file)"
else bad "launchd loaded + plist absent → expected unload+load, got: $(cat "$SIM/loaded-noplist.log") / $(cat "$SIM/loaded-noplist/out.txt")"; fi

run_branch loaded-noplist-strict 0 0 0 0 0 absent absent strict
LNP_DIR="$SIM/loaded-noplist-strict"
if grep -q "^launchctl unload .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$LNP_DIR.log" \
   && grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$LNP_DIR.log" \
   && grep -q "launchctl unload reported a failure" "$LNP_DIR/out.txt" \
   && grep -q "launchctl load reported a failure" "$LNP_DIR/out.txt"; then
  ok "launchd loaded + plist absent (STRICT stub: unload/load fail without the file) → both are still ATTEMPTED and both failures warned"
else bad "launchd loaded + plist absent, strict stub → expected both calls attempted + both warns, got: $(cat "$LNP_DIR.log") / $(cat "$LNP_DIR/out.txt")"; fi

# The strict case above is only discriminating because 'loose' tolerates a
# missing file: prove the stub really changes behaviour, or the pair proves
# nothing. Same inputs, loose stub → no warnings at all.
run_branch loaded-noplist-loose 0 0 0 0 0 absent absent loose
if [ ! -s "$SIM/loaded-noplist-loose.log" ] || ! grep -q "reported a failure" "$SIM/loaded-noplist-loose/out.txt" 2>/dev/null; then
  ok "strict-stub control: the loose stub reproduces the permissive baseline (no warnings) — the strict assertion is not vacuous"
else bad "strict-stub control: loose stub also failed — the strict case is not discriminating"; fi

run_branch unload-fails 0 1 0 0 0 absent
if grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/unload-fails.log" \
   && grep -q "unload reported a failure" "$SIM/unload-fails/out.txt"; then
  ok "unload failure → warned and still proceeded to load"
else bad "unload failure → expected warn + load, got: $(cat "$SIM/unload-fails/out.txt")"; fi

run_branch load-fails 0 0 1 0 0 absent
if grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/load-fails.log" \
   && grep -q "launchctl load reported a failure" "$SIM/load-fails/out.txt"; then
  ok "load failure → warned (pipeline status surfaced via pipefail)"
else bad "load failure → expected warn, got: $(cat "$SIM/load-fails/out.txt")"; fi

run_branch reload-fails 1 1 0 1 0 present
if grep -q "^systemctl --user restart fleet-gateway$" "$SIM/reload-fails.log" \
   && grep -q "daemon-reload reported a failure" "$SIM/reload-fails/out.txt"; then
  ok "daemon-reload failure → warned and still proceeded to restart"
else bad "daemon-reload failure → expected warn + restart, got: $(cat "$SIM/reload-fails/out.txt")"; fi

run_branch restart-fails 1 1 0 0 1 present
if grep -q "systemctl --user restart fleet-gateway reported a failure" "$SIM/restart-fails/out.txt"; then
  ok "restart failure → warned (pipeline status surfaced via pipefail)"
else bad "restart failure → expected warn, got: $(cat "$SIM/restart-fails/out.txt")"; fi

run_branch notloaded-unit 1 1 0 0 0 present
if grep -q "^systemctl --user daemon-reload$" "$SIM/notloaded-unit.log" \
   && grep -q "^systemctl --user restart fleet-gateway$" "$SIM/notloaded-unit.log" \
   && ! grep -q "^launchctl unload" "$SIM/notloaded-unit.log" \
   && ! grep -q "reported a failure" "$SIM/notloaded-unit/out.txt"; then
  ok "launchd absent + user unit → systemctl --user restart"
else bad "launchd absent + user unit → expected systemd restart, got: $(cat "$SIM/notloaded-unit.log")"; fi

run_branch notloaded-nounit 1 1 0 0 0 absent
if grep -q "^launchctl list com.fleet.fleet-gateway$" "$SIM/notloaded-nounit.log" \
   && [ "$(wc -l < "$SIM/notloaded-nounit.log")" -eq 1 ]; then
  ok "launchd absent + no unit → probe only, no action"
else bad "launchd absent + no unit → expected no-op, got: $(cat "$SIM/notloaded-nounit.log")"; fi

run_branch notloaded-plist 1 1 0 0 0 absent present
if grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/notloaded-plist.log" \
   && ! grep -q "^launchctl unload" "$SIM/notloaded-plist.log" \
   && ! grep -q "^systemctl" "$SIM/notloaded-plist.log" \
   && grep -q "Starting Fleet Gateway (first install)" "$SIM/notloaded-plist/out.txt" \
   && ! grep -q "reported a failure" "$SIM/notloaded-plist/out.txt"; then
  ok "plist installed but job not loaded → first-install launchctl load"
else bad "plist installed but job not loaded → expected load, got: $(cat "$SIM/notloaded-plist.log") / $(cat "$SIM/notloaded-plist/out.txt")"; fi

run_branch firstinstall-load-fails 1 1 1 0 0 absent present
if grep -q "^launchctl load .*/Library/LaunchAgents/com.fleet.fleet-gateway.plist$" "$SIM/firstinstall-load-fails.log" \
   && grep -q "launchctl load reported a failure" "$SIM/firstinstall-load-fails/out.txt"; then
  ok "first-install load failure → warned (pipeline status surfaced via pipefail)"
else bad "first-install load failure → expected warn, got: $(cat "$SIM/firstinstall-load-fails/out.txt")"; fi

# ── Darwin-guarded register wiring ───────────────────────────────────────────
# Nesting-aware closing-fi matcher: walk from the guard line counting open/close
# tokens per line (leading whitespace tolerated; elif is not a token — it closes
# nothing). Tokens are counted, not capped at one per line, so a line like
# `fi; fi` (inner and outer closing together) nets -2 and a one-line compound
# nets zero. The guard's OWN closing fi is where depth returns to 0 — a naive
# "first column-zero fi" mistakes an inner fi for the close. awk gsub keeps this
# portable (BSD grep has no -o). A line that mis-tokenizes errs toward depth 0
# EARLIER (smaller abs_fi), which rejects rather than accepts — fail-closed.
closing_fi() { # <file> <start_line> → echoes the absolute line of the guard's closing fi (empty if none)
  local f="$1" start="$2" depth=0 rel=0 line t t2 n_open n_close
  while IFS= read -r line; do
    rel=$((rel+1))
    [ "$rel" -lt "$start" ] && continue
    t="${line#"${line%%[![:space:]]*}"}"   # trim leading whitespace
    # Strip quoted spans and comments BEFORE tokenizing: keyword-like text
    # inside "..." / '...' or after # must not count as a control token.
    t2="$(printf '%s\n' "$t" | sed -e 's/"[^"]*"/""/g' -e "s/'[^']*'/''/g" -e 's/#.*//')"
    n_open="$(printf '%s\n' "$t2" | awk '{print gsub(/(^|[ ;])(if|for|while|until|case)([ ;])/,"&")}')"
    n_close="$(printf '%s\n' "$t2" | awk '{print gsub(/(^|[ ;])(fi|done|esac)([ ;]|$)/,"&")}')"
    depth=$((depth + n_open - n_close))
    if [ "$depth" -eq 0 ]; then
      echo "$rel"
      return 0
    fi
  done < "$f"
  return 1
}

wiring_checks() { # <file> → echoes FAILs, returns 0 if all pass
  local f="$1" fails=0
  grep -q 'if \[\[ "$(uname -s)" == "Darwin" \]\] && \[\[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" \]\]' "$f" \
    || { echo "missing Darwin+gateway.yaml guard"; fails=$((fails+1)); }
  grep -q '"${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \\' "$f" \
    || { echo "missing LaunchAgents install dest"; fails=$((fails+1)); }
  grep -q '"fleet-gateway" "restart_fleet_gateway"' "$f" \
    || { echo "missing unit label + restart command args"; fails=$((fails+1)); }
  grep -q 'restart_fleet_gateway) restart_fleet_gateway ;;' "$f" \
    || { echo "missing dispatch arm"; fails=$((fails+1)); }
  local guard_line install_line abs_fi
  # The guard is uniquely identified by BOTH conditions — the bare Darwin
  # conditional appears at other lines (221, 1326, 2426, 3377) and would
  # anchor the containment walk at the wrong block.
  guard_line="$(grep -n 'if \[\[ "$(uname -s)" == "Darwin" \]\] && \[\[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" \]\]' "$f" | cut -d: -f1 | head -1)"
  install_line="$(grep -n '"${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist"' "$f" | cut -d: -f1 | head -1)"
  abs_fi=""
  if [ -n "$guard_line" ]; then
    abs_fi="$(closing_fi "$f" "$guard_line")"
  fi
  if [ -n "$guard_line" ] && [ -n "$install_line" ] && [ -n "$abs_fi" ]; then
    # The install must sit AFTER the guard line and BEFORE that guard's
    # matching closing fi — an install moved below the fi is NOT guarded.
    if [ "$install_line" -le "$guard_line" ] || [ "$install_line" -ge "$abs_fi" ]; then
      echo "LaunchAgents install NOT inside the Darwin guard (order)"; fails=$((fails+1))
    fi
  else
    echo "cannot locate guard/install/fi lines for the order check"; fails=$((fails+1)); fi
  [ "$fails" -eq 0 ]
}

if wiring_checks "$UPDATE_SH"; then
  ok "Darwin-guarded plist install wiring present (guard → dest → args → dispatch, in order)"
else bad "Darwin wiring: $UPDATE_SH failed the checks above"; fi

# ── Execute the real registration guard with stubbed uname/register ───────────
# This evaluates only the extracted conditional block; no deploy or service
# side effect occurs. Verify the exact register arguments in the configured
# Darwin case and no call for missing config or non-Darwin hosts.
run_registration_probe() {
  local name="$1" os="$2" config="$3" source_script="$4"
  local case_dir="$SIM/register-$name" deploy_home="$SIM/register-$name/deploy"
  local case_home="$SIM/register-$name/home" guard_line restart_line abs_fi
  mkdir -p "$case_dir/bin" "$case_home"
  mkdir -p "$deploy_home"
  if [ "$config" = present ]; then : > "$deploy_home/gateway.yaml"; fi
  cat > "$case_dir/bin/uname" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$FAKE_UNAME"
STUB
  chmod +x "$case_dir/bin/uname"
  : > "$case_dir/register.log"
  if ! grep -qF '"fleet-gateway" "restart_fleet_gateway"' "$source_script"; then
    echo "fleet-gateway register args missing in $source_script" >&2
    return 1
  fi
  restart_line="$(grep -nF '"fleet-gateway" "restart_fleet_gateway"' "$source_script" | tail -1 | cut -d: -f1)"
  guard_line="$(awk -v stop="$restart_line" -v marker='if [[ "$(uname -s)" == "Darwin"' 'NR < stop && index($0, marker) { line=NR } END { print line }' "$source_script")"
  if [ -z "$guard_line" ]; then
    echo "Darwin registration guard missing in $source_script" >&2
    return 1
  fi
  # Nesting-aware close (shared closing_fi helper): a naive /^fi$/ extraction
  # would stop at an inner fi and ship an incomplete block (register never
  # runs). The fixture test below proves the complete block is executed.
  abs_fi="$(closing_fi "$source_script" "$guard_line")"
  if [ -z "$abs_fi" ]; then
    echo "could not find the closing fi for the Darwin guard in $source_script" >&2
    return 1
  fi
  sed -n "${guard_line},${abs_fi}p" "$source_script" > "$case_dir/register-block.sh"
  if [ ! -s "$case_dir/register-block.sh" ]; then
    echo "registration block extraction was empty" >&2
    return 1
  fi
  (
    export HOME="$case_home" FLEET_DEPLOY_HOME="$deploy_home"
    export PATH="$case_dir/bin:$PATH" FAKE_UNAME="$os"
    export REGISTER_LOG="$case_dir/register.log"
    register() { printf '%s\n' "$#" "$@" >> "$REGISTER_LOG"; }
    source "$case_dir/register-block.sh"
  ) || { echo "registration block execution failed" >&2; return 1; }
  if [ "$os" = Darwin ] && [ "$config" = present ]; then
    printf '4\ndocs/templates/com.fleet.fleet-gateway.plist\n%s/Library/LaunchAgents/com.fleet.fleet-gateway.plist\nfleet-gateway\nrestart_fleet_gateway\n' "$case_home" > "$case_dir/expected.log"
    if ! cmp -s "$case_dir/expected.log" "$case_dir/register.log"; then
      echo "configured Darwin register args mismatch" >&2
      return 1
    fi
  elif [ -s "$case_dir/register.log" ]; then
    if [ "$os" = Darwin ]; then
      echo "Darwin without gateway.yaml still called register" >&2
    else
      echo "non-Darwin host called register" >&2
    fi
    return 1
  fi
}

registration_behavior() {
  local source_script="$1" tag="$2"
  run_registration_probe "$tag-darwin-config" Darwin present "$source_script" || return 1
  run_registration_probe "$tag-darwin-no-config" Darwin absent "$source_script" || return 1
  run_registration_probe "$tag-linux-config" Linux present "$source_script" || return 1
}

if registration_behavior "$UPDATE_SH" real; then
  ok "registration runtime: Darwin+config registers exact plist arguments; missing config/Linux skip"
else bad "registration runtime: expected Darwin/config gate or arguments were wrong"; fi

# RED controls prove the runtime probe detects a weakened config guard and an
# incorrect destination rather than passing without observing register() calls.
NO_CONFIG_GUARD="$SIM/no-config-guard.sh"
sed 's| && .*gateway.yaml.*; then|; then|' "$UPDATE_SH" > "$NO_CONFIG_GUARD"
if registration_behavior "$NO_CONFIG_GUARD" weakened-config > "$SIM/no-config-guard.out" 2>&1; then
  bad "registration RED control: missing-config install was not detected"
elif grep -q "Darwin without gateway.yaml still called register" "$SIM/no-config-guard.out"; then
  ok "registration RED control: weakened config guard is rejected"
else bad "registration RED control: failure was not the missing-config case"; fi

WRONG_REGISTER_DEST="$SIM/wrong-register-destination.sh"
sed 's|Library/LaunchAgents/|Library/WrongAgents/|' "$UPDATE_SH" > "$WRONG_REGISTER_DEST"
if registration_behavior "$WRONG_REGISTER_DEST" wrong-destination > "$SIM/wrong-destination.out" 2>&1; then
  bad "registration RED control: incorrect destination was not detected"
elif grep -q "configured Darwin register args mismatch" "$SIM/wrong-destination.out"; then
  ok "registration RED control: incorrect destination is rejected"
else bad "registration RED control: failure was not the destination mismatch"; fi

# A guard containing a nested inner if must still extract the COMPLETE outer
# block and execute register — a naive /^fi$/ extraction stops at the inner fi
# and ships an incomplete block (register never runs, probe fails). This pins
# the ADV-8711-2 fix: the probe uses the same nesting-aware closing_fi helper
# as the structural checks.
NESTED_GUARD="$SIM/nested-guard.sh"
sed '/if \[\[ "$(uname -s)" == "Darwin"/a\
  if true; then :; fi
' "$UPDATE_SH" > "$NESTED_GUARD"
if registration_behavior "$NESTED_GUARD" nested > "$SIM/nested.out" 2>&1; then
  ok "registration probe: inner if inside the guard still executes the complete block"
else bad "registration probe: nested guard failed — $(cat "$SIM/nested.out")"; fi

# ── Evidence regenerate script: drift detection (ADV-8711) ───────────────────
# The committed regenerate target must reject a committed capture whose body no
# longer matches a fresh run, WITHOUT replacing it. Run it against a copy of the
# committed capture with a fast stub command (override, so it never recurses
# into this suite) and assert exit 1 + the capture stays untouched.
REGEN=docs/evidence/regenerate-fleet-gateway-plist-install.sh
DRIFT_OUT="$SIM/drift-evidence.txt"
cp docs/evidence/fleet-gateway-plist-install-2026-12-01.txt "$DRIFT_OUT"
if FLEET_GATEWAY_EVIDENCE_OUT="$DRIFT_OUT" FLEET_GATEWAY_EVIDENCE_CMD='printf "fresh body marker that differs from the committed capture\n"' bash "$REGEN" > "$SIM/drift.log" 2>&1; then
  bad "evidence drift control: regenerate succeeded when fresh output differs"
elif grep -q "evidence drift" "$SIM/drift.log" \
   && cmp -s "$DRIFT_OUT" docs/evidence/fleet-gateway-plist-install-2026-12-01.txt; then
  ok "evidence drift control: fresh/committed mismatch rejected, capture untouched"
else bad "evidence drift control: wrong failure — $(cat "$SIM/drift.log")"; fi

# A FAILING gate command must propagate its nonzero rc through make-evidence
# and out of the regenerate script (set -euo pipefail), leaving the capture
# untouched — a broken run is never a clean artifact.
GATE_FAIL_OUT="$SIM/gate-fail-evidence.txt"
cp docs/evidence/fleet-gateway-plist-install-2026-12-01.txt "$GATE_FAIL_OUT"
if FLEET_GATEWAY_EVIDENCE_OUT="$GATE_FAIL_OUT" FLEET_GATEWAY_EVIDENCE_CMD='echo gate failed; exit 7' bash "$REGEN" > "$SIM/gatefail.log" 2>&1; then
  bad "gate-failure control: regenerate succeeded despite gate exit 7"
elif grep -q "wrapped command exited 7" "$SIM/gatefail.log" \
   && cmp -s "$GATE_FAIL_OUT" docs/evidence/fleet-gateway-plist-install-2026-12-01.txt; then
  ok "gate-failure control: nonzero gate rc propagates, capture untouched"
else bad "gate-failure control: wrong behavior — $(cat "$SIM/gatefail.log")"; fi

# Clean-match path: a fresh run whose body is identical to the committed body
# must install cleanly (the regenerate script's baseline behavior). The stub
# reproduces the committed body exactly (sed extraction), so no recursion.
MATCH_OUT="$SIM/match-evidence.txt"
cp docs/evidence/fleet-gateway-plist-install-2026-12-01.txt "$MATCH_OUT"
if FLEET_GATEWAY_EVIDENCE_OUT="$MATCH_OUT" FLEET_GATEWAY_EVIDENCE_CMD='sed -n "5,\$p" docs/evidence/fleet-gateway-plist-install-2026-12-01.txt | sed "\$d"' bash "$REGEN" > "$SIM/match.log" 2>&1; then
  ok "evidence match control: identical fresh body installs cleanly"
else bad "evidence match control: clean-match path failed — $(cat "$SIM/match.log")"; fi

# Empty generated body: a stub that emits nothing produces a capture whose
# extracted body is empty; the script must reject it (structural validation)
# and leave the capture untouched — an empty body must never "match".
EMPTY_OUT="$SIM/empty-body-evidence.txt"
cp docs/evidence/fleet-gateway-plist-install-2026-12-01.txt "$EMPTY_OUT"
if FLEET_GATEWAY_EVIDENCE_OUT="$EMPTY_OUT" FLEET_GATEWAY_EVIDENCE_CMD='true' bash "$REGEN" > "$SIM/empty.log" 2>&1; then
  bad "empty-body control: regenerate succeeded with an empty generated body"
elif grep -q "regenerated body is empty" "$SIM/empty.log" \
   && cmp -s "$EMPTY_OUT" docs/evidence/fleet-gateway-plist-install-2026-12-01.txt; then
  ok "empty-body control: empty generated body rejected, capture untouched"
else bad "empty-body control: wrong behavior — $(cat "$SIM/empty.log")"; fi

# ── Malformed committed capture ─────────────────────────────────────────────
# ADV-8711 (r16, low): the empty-body control above cannot prove the STRUCTURAL
# validation, because that check runs before the body extraction and an empty
# body is caught later by a different guard. A capture missing its make-evidence
# header or its sha256 trailer would otherwise be compared — and accepted — as a
# valid baseline. Both variants must be rejected with their own message and the
# committed capture must stay byte-identical.
malformed_case() { # <transform: header|trailer>
  local variant="$1" src="$SIM/malformed-$1.txt" snap="$SIM/malformed-$1.snap" log="$SIM/malformed-$1.log"
  cp docs/evidence/fleet-gateway-plist-install-2026-12-01.txt "$src"
  case "$variant" in
    header)  sed '1d' "$src" > "$src.new" ;;   # drop the `Running: ` line
    trailer) sed '$d' "$src" > "$src.new" ;;   # drop the `sha256: ` line
    *) echo "unknown malformed variant: $variant" >&2; return 2 ;;
  esac
  mv "$src.new" "$src"
  cp "$src" "$snap"
  if FLEET_GATEWAY_EVIDENCE_OUT="$src" FLEET_GATEWAY_EVIDENCE_CMD='printf "fresh body marker\n"' bash "$REGEN" > "$log" 2>&1; then
    echo "[$variant: accepted a malformed capture]"; return 1
  fi
  case "$variant" in
    header)  grep -q "missing Running header" "$log"   || { echo "[$variant: wrong refusal: $(cat "$log")]"; return 1; } ;;
    trailer) grep -q "missing sha256 trailer" "$log"   || { echo "[$variant: wrong refusal: $(cat "$log")]"; return 1; } ;;
  esac
  cmp -s "$src" "$snap" || { echo "[$variant: capture was modified]"; return 1; }
  return 0
}
MALFORMED_REPORT=""
for variant in header trailer; do
  # `|| true` keeps a failing case from aborting the harness under set -e:
  # the failure is reported through MALFORMED_REPORT, not by exiting early.
  variant_out="$(malformed_case "$variant" || true)"
  MALFORMED_REPORT="${MALFORMED_REPORT}${variant_out}"
done
if [ -z "$MALFORMED_REPORT" ]; then
  ok "malformed-capture control: missing Running header and missing sha256 trailer both rejected, captures untouched"
else bad "malformed-capture control: $MALFORMED_REPORT"; fi

# ── Tokenizer semantics on the REAL guard line (r9 finding) ──────────────────
# The open-token regex matches `if [[ ...` via the SPACE after `if`
# (([ ;]) following the keyword). Pin that here on the production line so a
# future "fix" that breaks `if [[` recognition fails this test.
GUARD_LINE_TXT="$(grep -m1 'if \[\[ "$(uname -s)" == "Darwin" \]\] && \[\[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" \]\]' "$UPDATE_SH")"
G_T2="$(printf '%s\n' "$GUARD_LINE_TXT" | sed -e 's/"[^"]*"/""/g' -e "s/'[^']*'/''/g" -e 's/#.*//')"
G_OPEN="$(printf '%s\n' "$G_T2" | awk '{print gsub(/(^|[ ;])(if|for|while|until|case)([ ;])/,"&")}')"
G_CLOSE="$(printf '%s\n' "$G_T2" | awk '{print gsub(/(^|[ ;])(fi|done|esac)([ ;]|$)/,"&")}')"
if [ "$G_OPEN" = 1 ] && [ "$G_CLOSE" = 0 ]; then
  ok "guard-line tokenizer: the real 'if [[ ...' line counts as one open, zero close"
else bad "guard-line tokenizer: got n_open=$G_OPEN n_close=$G_CLOSE on the real guard line"; fi

# ── RED control: strip the Darwin block, the wiring checks must FAIL ─────────
STRIPPED="$SIM/fu-stripped.sh"
sed '/if \[\[ "$(uname -s)" == "Darwin" \]\]/,/^fi$/d' "$UPDATE_SH" > "$STRIPPED"
if ! wiring_checks "$STRIPPED"; then
  ok "RED control: wiring checks fail when the Darwin block is removed"
else bad "RED control: wiring checks still pass on a stripped copy (test is vacuous)"; fi

# ── RED control: install placed AFTER the guard's closing fi must FAIL ───────
AFTER_FI="$SIM/after-fi.sh"
cat > "$AFTER_FI" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
fi
register "docs/templates/com.fleet.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
         "fleet-gateway" "restart_fleet_gateway"
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if ! wiring_checks "$AFTER_FI"; then
  ok "RED control: wiring checks fail when the install sits after the guard's fi"
else bad "RED control: install-after-fi passed the wiring checks (containment not enforced)"; fi

# ── Discriminating fixture: nested conditional, install INSIDE the outer guard
#    (between the inner fi and the outer fi) must PASS — a naive first-fi
#    matcher would mistake the inner fi for the outer close and reject it. ────
NESTED="$SIM/nested.sh"
cat > "$NESTED" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  if [[ -n "${SOME_VAR:-}" ]]; then
    register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
  fi
  register "docs/templates/com.fleet.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
           "fleet-gateway" "restart_fleet_gateway"
fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$NESTED"; then
  ok "nested fixture: install between inner fi and outer fi passes (nesting-aware matcher)"
else bad "nested fixture: legit install inside the outer guard was rejected"; fi

# ── Shell-form fixtures (r4 finding: the walk must not misparse valid forms) ──
INDENTED="$SIM/indented.sh"
cat > "$INDENTED" <<'FIXTURE'
  if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
    register "docs/templates/com.fleet.fleet-gateway.plist" \
             "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
             "fleet-gateway" "restart_fleet_gateway"
  fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$INDENTED"; then
  ok "indented-guard fixture: install inside an indented guard passes"
else bad "indented-guard fixture: legit install inside an indented guard was rejected"; fi

ELIF="$SIM/elif.sh"
cat > "$ELIF" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  if [[ -n "${SOME_VAR:-}" ]]; then
    register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
  elif [[ -z "${SOME_VAR:-}" ]]; then
    register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
  fi
  register "docs/templates/com.fleet.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
           "fleet-gateway" "restart_fleet_gateway"
fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$ELIF"; then
  ok "elif fixture: install inside a guard containing an if/elif construct passes (elif is not a close)"
else bad "elif fixture: elif line broke the depth walk"; fi

ONELINE="$SIM/oneline.sh"
cat > "$ONELINE" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"; fi
register "docs/templates/com.fleet.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
         "fleet-gateway" "restart_fleet_gateway"
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if ! wiring_checks "$ONELINE"; then
  ok "one-line-guard fixture: install after a one-line guard fails (outside it)"
else bad "one-line-guard fixture: install outside a one-line guard passed"; fi

# ── Fixture (r5 finding): inner and outer close on the SAME line — the install
#    after that line is outside the guard and must be rejected. ───────────────
SAMELINE="$SIM/sameline-close.sh"
cat > "$SAMELINE" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  if [[ -n "${SOME_VAR:-}" ]]; then
    register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
  fi; fi
register "docs/templates/com.fleet.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
         "fleet-gateway" "restart_fleet_gateway"
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if ! wiring_checks "$SAMELINE"; then
  ok "same-line-close fixture: install after inner+outer closing together fails (outside)"
else bad "same-line-close fixture: install outside a double-closed guard passed"; fi

# ── Fixture (r6 finding): keyword text in COMMENTS must not perturb depth ────
COMMENT_IN="$SIM/comment-inside.sh"
cat > "$COMMENT_IN" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  # fi for while case done esac if then — comment keywords must not perturb depth
  register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
  register "docs/templates/com.fleet.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
           "fleet-gateway" "restart_fleet_gateway"
fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$COMMENT_IN"; then
  ok "comment-keywords fixture: install inside a guard with keyword comments passes (comments stripped)"
else bad "comment-keywords fixture: comment text perturbed the depth walk"; fi

COMMENT_OUT="$SIM/comment-outside.sh"
cat > "$COMMENT_OUT" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then
  # fi for while case done esac — comment keywords inside the guard
  register "docs/templates/com.fleet.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.fleet.fleet-gateway.plist"
fi
register "docs/templates/com.fleet.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
         "fleet-gateway" "restart_fleet_gateway"
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if ! wiring_checks "$COMMENT_OUT"; then
  ok "comment-outside fixture: keyword comments cannot make an outside install pass"
else bad "comment-outside fixture: an outside install passed despite keyword comments"; fi

# ── Fixture (r8 finding): `then` on its OWN line (valid bash) — the open
#    token is the `if` line, independent of where `then` sits. ───────────────
THEN_NL="$SIM/then-newline.sh"
cat > "$THEN_NL" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]
then
  register "docs/templates/com.fleet.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.fleet.fleet-gateway.plist" \
           "fleet-gateway" "restart_fleet_gateway"
fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$THEN_NL"; then
  ok "then-on-own-line fixture: install inside a guard whose then is on the next line passes"
else bad "then-on-own-line fixture: legit install was rejected"; fi

# ── Harness exit-status controls ────────────────────────────────────────────
# Prove both failure paths return nonzero: empty extraction exits immediately;
# an assertion failure reaches the final status check. Nested runs skip these
# controls to prevent recursion.
if [[ "${RFG_SKIP_EXIT_STATUS_CONTROLS:-0}" != 1 ]]; then
  NO_FUNCTION="$SIM/no-function.sh"
  sed '/^restart_fleet_gateway()/,/^}/d' "$UPDATE_SH" > "$NO_FUNCTION"
  if RFG_SKIP_EXIT_STATUS_CONTROLS=1 FU_UPDATE_SH="$NO_FUNCTION" bash "$0" > "$SIM/empty-extract.out" 2>&1; then
    bad "empty extraction: test harness unexpectedly returned 0"
  else
    rc=$?
    if [ "$rc" -eq 1 ] && [ -s "$SIM/empty-extract.out" ] \
       && grep -q "empty block" "$SIM/empty-extract.out"; then
      ok "empty extraction: test harness reports failure with exit 1"
    else bad "empty extraction: expected diagnostic + exit 1, got rc=$rc"; fi
  fi

  ASSERTION_FAIL="$SIM/assertion-fails.sh"
  sed 's/Restarting Fleet Gateway/Stopped Fleet Gateway/' "$UPDATE_SH" > "$ASSERTION_FAIL"
  if RFG_SKIP_EXIT_STATUS_CONTROLS=1 FU_UPDATE_SH="$ASSERTION_FAIL" bash "$0" > "$SIM/assertion-fail.out" 2>&1; then
    bad "assertion failure: test harness unexpectedly returned 0"
  else
    rc=$?
    if [ "$rc" -eq 1 ] && [ -s "$SIM/assertion-fail.out" ] \
       && grep -q "FAIL: launchd loaded" "$SIM/assertion-fail.out" \
       && grep -Eq 'test: .* pass, [1-9][0-9]* fail' "$SIM/assertion-fail.out"; then
      ok "assertion failure: test harness reports failure with exit 1"
    else bad "assertion failure: expected failed assertion + exit 1, got rc=$rc"; fi
  fi
fi

echo ""
echo "━━━ restart-fleet-gateway test: ${PASS} pass, ${FAIL} fail ━━━"
if [ "$FAIL" -ne 0 ]; then exit 1; fi
exit 0
