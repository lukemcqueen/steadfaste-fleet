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
  local name="$1" lc_rc="$2" unload_rc="$3" load_rc="$4" reload_rc="$5" restart_rc="$6" unit_state="$7"
  local log="$SIM/$name.log" case_dir="$SIM/$name"
  : > "$log"
  mkdir -p "$case_dir/bin" "$case_dir/home/.config/systemd/user"
  if [ "$unit_state" = present ]; then
    : > "$case_dir/home/.config/systemd/user/fleet-gateway.service"
  fi
  cat > "$case_dir/bin/launchctl" <<EOF
#!/usr/bin/env bash
echo "launchctl \$*" >> "$log"
case "\$1" in
  list)   exit $lc_rc ;;
  unload) exit $unload_rc ;;
  load)   exit $load_rc ;;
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
    # Re-declare the PRODUCTION shell options explicitly (fleet-update.sh runs
    # set -euo pipefail at its top): the extracted function must be exercised
    # under exactly the semantics it ships with, so a failure path that would
    # abort under set -e is proven to warn-and-continue instead.
    set -euo pipefail
    source "$SIM/rfg.sh"
    restart_fleet_gateway ) > "$case_dir/out.txt" 2>&1
}

run_branch loaded 0 0 0 0 0 absent
if grep -q "^launchctl list com.hermes.fleet-gateway$" "$SIM/loaded.log" \
   && grep -q "^launchctl unload .*/Library/LaunchAgents/com.hermes.fleet-gateway.plist$" "$SIM/loaded.log" \
   && grep -q "^launchctl load .*/Library/LaunchAgents/com.hermes.fleet-gateway.plist$" "$SIM/loaded.log" \
   && ! grep -q "^systemctl" "$SIM/loaded.log" \
   && grep -q "Restarting Fleet Gateway" "$SIM/loaded/out.txt" \
   && ! grep -q "reported a failure" "$SIM/loaded/out.txt"; then
  ok "launchd loaded → unload+load of the LaunchAgents plist"
else bad "launchd loaded → expected unload+load, got: $(cat "$SIM/loaded.log")"; fi

run_branch unload-fails 0 1 0 0 0 absent
if grep -q "^launchctl load .*/Library/LaunchAgents/com.hermes.fleet-gateway.plist$" "$SIM/unload-fails.log" \
   && grep -q "unload reported a failure" "$SIM/unload-fails/out.txt"; then
  ok "unload failure → warned and still proceeded to load"
else bad "unload failure → expected warn + load, got: $(cat "$SIM/unload-fails/out.txt")"; fi

run_branch load-fails 0 0 1 0 0 absent
if grep -q "^launchctl load .*/Library/LaunchAgents/com.hermes.fleet-gateway.plist$" "$SIM/load-fails.log" \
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
if grep -q "^launchctl list com.hermes.fleet-gateway$" "$SIM/notloaded-nounit.log" \
   && [ "$(wc -l < "$SIM/notloaded-nounit.log")" -eq 1 ]; then
  ok "launchd absent + no unit → probe only, no action"
else bad "launchd absent + no unit → expected no-op, got: $(cat "$SIM/notloaded-nounit.log")"; fi

# ── Darwin-guarded register wiring ───────────────────────────────────────────
wiring_checks() { # <file> → echoes FAILs, returns 0 if all pass
  local f="$1" fails=0
  grep -q 'if \[\[ "$(uname -s)" == "Darwin" \]\] && \[\[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" \]\]' "$f" \
    || { echo "missing Darwin+gateway.yaml guard"; fails=$((fails+1)); }
  grep -q '"${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \\' "$f" \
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
  install_line="$(grep -n '"${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist"' "$f" | cut -d: -f1 | head -1)"
  abs_fi=""
  if [ -n "$guard_line" ]; then
    # Nesting-aware closing-fi matcher: walk from the guard line counting
    # open/close tokens per line (leading whitespace tolerated; elif is not a
    # token — it closes nothing). Tokens are counted, not capped at one per
    # line, so a line like `fi; fi` (inner and outer closing together) nets
    # -2 and a one-line compound nets zero. The guard's OWN closing fi is
    # where depth returns to 0 — a naive "first column-zero fi" mistakes an
    # inner fi for the close. awk gsub keeps this portable (BSD grep has no
    # -o). A line that mis-tokenizes errs toward depth 0 EARLIER (smaller
    # abs_fi), which rejects rather than accepts — fail-closed.
    local depth=0 rel=0 line t t2 n_open n_close
    while IFS= read -r line; do
      rel=$((rel+1))
      t="${line#"${line%%[![:space:]]*}"}"   # trim leading whitespace
      # Strip quoted spans and comments BEFORE tokenizing: keyword-like text
      # inside "..." / '...' or after # must not count as a control token.
      t2="$(printf '%s\n' "$t" | sed -e 's/"[^"]*"/""/g' -e "s/'[^']*'/''/g" -e 's/#.*//')"
      n_open="$(printf '%s\n' "$t2" | awk '{print gsub(/(^|[ ;])(if|for|while|until|case)([ ;])/,"&")}')"
      n_close="$(printf '%s\n' "$t2" | awk '{print gsub(/(^|[ ;])(fi|done|esac)([ ;]|$)/,"&")}')"
      depth=$((depth + n_open - n_close))
      if [ "$depth" -eq 0 ]; then
        abs_fi=$((guard_line + rel - 1))
        break
      fi
    done < <(sed -n "${guard_line},\$p" "$f")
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
  register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
fi
register "docs/templates/com.hermes.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
    register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
  fi
  register "docs/templates/com.hermes.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
    register "docs/templates/com.hermes.fleet-gateway.plist" \
             "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
    register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
  elif [[ -z "${SOME_VAR:-}" ]]; then
    register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
  fi
  register "docs/templates/com.hermes.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
           "fleet-gateway" "restart_fleet_gateway"
fi
restart_fleet_gateway) restart_fleet_gateway ;;
FIXTURE
if wiring_checks "$ELIF"; then
  ok "elif fixture: install inside a guard containing an if/elif construct passes (elif is not a close)"
else bad "elif fixture: elif line broke the depth walk"; fi

ONELINE="$SIM/oneline.sh"
cat > "$ONELINE" <<'FIXTURE'
if [[ "$(uname -s)" == "Darwin" ]] && [[ -f "${FLEET_DEPLOY_HOME}/gateway.yaml" ]]; then register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"; fi
register "docs/templates/com.hermes.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
    register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
  fi; fi
register "docs/templates/com.hermes.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
  register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
  register "docs/templates/com.hermes.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
  register "docs/templates/com.hermes.fleet-gateway.plist" "${FLEET_DEPLOY_HOME}/templates/com.hermes.fleet-gateway.plist"
fi
register "docs/templates/com.hermes.fleet-gateway.plist" \
         "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
  register "docs/templates/com.hermes.fleet-gateway.plist" \
           "${HOME}/Library/LaunchAgents/com.hermes.fleet-gateway.plist" \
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
