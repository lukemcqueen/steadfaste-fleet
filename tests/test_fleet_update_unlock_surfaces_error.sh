#!/usr/bin/env bash
# Regression test: fleet-update.sh must SURFACE hermes-plugin-lock unlock
# failures instead of swallowing them (2026-12-08 incident).
#
# The original failure: the deploy stopped at `cp: cannot create regular file
# '.../loop-gov-mcp.py': Operation not permitted` because the immutable flag
# was never cleared. Root cause: `sudo -n hermes-plugin-lock unlock
# --fleet-update 2>/dev/null || true` swallowed the sudo failure (a sandbox
# with "no new privileges" cannot run sudo), so the script continued to the
# copy, which failed obscurely and aborted the whole deploy.
# Incident record: fix commits c9aa2d73 + c309ac56 (2026-12-08); the
# pre-fix RED baseline is reproducible from the still-reachable pre-rebase
# object: `git cat-file -p bfca9dda:ops/scripts/fleet-update.sh > /tmp/prefix.sh
# && FLEET_UPDATE_SCRIPT=/tmp/prefix.sh bash tests/test_fleet_update_unlock_surfaces_error.sh`
# → 11 pass / 29 fail, exit 1 (the old `2>/dev/null || true` swallow visible
# in the warnings and the leaked `UNLOCKED:` stdout). bfca9dda is not in HEAD's ancestry (rebase rewrote it),
# but the object is retained in the store; if it is ever gc'd, the RED
# baseline is still recorded in commit ce0fb523's message ("fails 8/8
# against the pre-fix revision"). NOTE: that 8/8 is an EARLIER, smaller
# test revision measured against the same pre-fix script; the 8/19 recorded
# at commit time was an intermediate assertion set, and the CURRENT set
# measures 11 pass / 29 fail (40 emissions = 31 case assertions + 10
# token-loop checks of which 7 fire FAIL against pre-fix — the other 3
# tokens are present and emit nothing — + 2 one-off guards: the
# swallow-pattern grep and the EUID-substitution check). Each number is a
# different measurement of the same pre-fix script, not a contradiction.
# The leak assertions (cases 2/4b/4d/5b) prove the pre-fix `2>/dev/null ||
# true` really leaked the helper's `UNLOCKED:` stdout — exactly the
# swallow the fix removed.
#
# Fix (c9aa2d73/c309ac56): capture stderr only (`2>&1 >/dev/null`) and warn with the
# real error + remediation instead of discarding it. On success: still silent
# (no warning), and the helper's `UNLOCKED:` stdout confirmation is now
# DISCARDED (pre-fix `2>/dev/null || true` redirected stderr only, so the
# confirmation leaked to the caller's stdout — a separate defect from the
# stderr swallow; the leak assertions cover it).
#
# CONTRACT WITH THE SIBLING (ops/scripts/fleet-update.sh): this test extracts
# the REAL Linux unlock block and the copy_file (Site A) block from the
# committed script and drives them with stubbed sudo/helper. The load-bearing
# tokens below (`local _unlock_err`, `2>&1 >/dev/null`, `warn`,
# `hermes-plugin-lock`, `$EUID -eq 0`, `bash "$_lock_helper" unlock`, and the
# Site A set) pin the script's behavior: if the sibling's unlock logic drifts
# (reverts to swallowing, renames the helper, drops the EUID branch), the
# token loop fails and this test goes RED. A change to the sibling that
# legitimately reworks these lines must update this test in the SAME commit.
#
# This test drives the REAL function body extracted from the committed script
# with a stubbed `sudo` on PATH, proving:
#   (a) failure  → warning contains the captured sudo stderr
#   (b) failure  → execution CONTINUES (no set -e abort; returns 0)
#   (c) success  → no warning emitted, no stderr leak
# and covers BOTH unlock sites:
#   Site A: copy_file (per-file unlock, `_lock_bin` resolution + echo fallback)
#   Site B: check_each_mapped_file (batch unlock) — both branches:
#     branch 1: `command -v hermes-plugin-lock` resolves on PATH
#     branch 2: fallback `$_lock_helper` (FLEET_DEPLOY_HOME/scripts/...)
#
# Run: bash tests/test_fleet_update_unlock_surfaces_error.sh
set -u

SCRIPT="${FLEET_UPDATE_SCRIPT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/ops/scripts/fleet-update.sh}"
PASS=0; FAIL=0
note() { echo "PASS: $1"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $1"; FAIL=$((FAIL+1)); }

# ── Extract the Linux unlock block from the real script ────────────────
# The block lives inside check_each_mapped_file(); we cut from the Linux
# comment through the 4-space `    fi` that closes the `if command -v` /
# `elif [[ -f ]]` chain (the `fi` that closes the enclosing Darwin/Linux
# branch is 2-space indented and comes after). We then wrap it in a
# function and source it with stubs in scope.
# Load-bearing tokens must be present, else the extraction is stale.
block="$(awk '
  /# Linux: non-root chattr -i fails with/ {on=1}
  on {print}
  on && /^    fi$/ {exit}
' "$SCRIPT")"
if [[ -z "$block" ]]; then
  bad "could not extract Linux unlock block from $SCRIPT"
  echo "━━━ unlock block test: ${PASS} pass, ${FAIL} fail ━━━"
  [[ "$FAIL" -eq 0 ]]
  exit $?
fi
for tok in 'local _unlock_err' '2>&1 >/dev/null' 'warn' 'hermes-plugin-lock' '$EUID -eq 0' 'bash "$_lock_helper" unlock'; do
  if ! grep -qF -- "$tok" <<<"$block"; then
    bad "extracted block missing load-bearing token: $tok (script drifted?)"
  fi
done
# The old swallowing pattern must be GONE from the sudo (Linux) unlock path.
# (The macOS branch keeps `2>/dev/null || true` — owner-level chflags, no
# sudo, not the failure mode this test guards.)
# Match ANY sudo unlock line, whatever helper name it uses — the pre-fix
# forms were `sudo -n hermes-plugin-lock unlock ...` AND
# `sudo -n "$_lock_helper" unlock ...` / `sudo -n "$_lock_bin" unlock ...`,
# so a revert at the fallback sites must be caught too, not just the
# command -v branch.
if grep -qE 'sudo[[:space:]]+-n[[:space:]]+.*(hermes-plugin-lock|\$_lock_helper|\$_lock_bin).*unlock[^|]*2>/dev/null[[:space:]]*\|\|[[:space:]]*true' "$SCRIPT"; then
  bad "script still contains the swallowing pattern (2>/dev/null || true after unlock)"
fi

# ── Harness: stub sudo on PATH, source the real block ──────────────────
TMP="$(mktemp -d)"
export TMP   # the stub sudo heredoc references $TMP at RUNTIME; export it so
             # the stub resolves the same mktemp dir even if the ambient shell
             # does not export TMP (fragile without this)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/deploy/scripts"

cat > "$TMP/bin/sudo" <<'EOF'
#!/usr/bin/env bash
# Stub sudo: behavior driven by env STUB_SUDO_RC / STUB_SUDO_ERR.
# Records the exact argv it was called with, so the test can assert WHICH
# helper path the script resolved (STUB_SUDO_ARGV, default $TMP/sudo.argv).
printf '%s\n' "$*" >> "${STUB_SUDO_ARGV:-$TMP/sudo.argv}"
if [[ "${STUB_SUDO_RC:-0}" != "0" ]]; then
  printf '%s\n' "${STUB_SUDO_ERR:-sudo: a password is required}" >&2
  exit "$STUB_SUDO_RC"
fi
# success: mimic the real helper's stdout confirmation lines
printf 'UNLOCKED: %s\n' "$*" >&1
exit 0
EOF
chmod +x "$TMP/bin/sudo"

# A fake hermes-plugin-lock that command -v must find (branch 1).
touch "$TMP/bin/hermes-plugin-lock"; chmod +x "$TMP/bin/hermes-plugin-lock"
# A deploy-home helper copy (branch 2 fallback + root branch). Stub behavior
# driven by env STUB_HELPER_RC / STUB_HELPER_ERR (root branch runs it via bash).
cat > "$TMP/deploy/scripts/hermes-plugin-lock" <<'EOF'
#!/usr/bin/env bash
if [[ "${STUB_HELPER_RC:-0}" != "0" ]]; then
  printf '%s\n' "${STUB_HELPER_ERR:-helper: unlock failed}" >&2
  exit "$STUB_HELPER_RC"
fi
printf 'UNLOCKED: helper\n' >&1
exit 0
EOF
chmod +x "$TMP/deploy/scripts/hermes-plugin-lock"

warn() { WARN_LOG+="$*"$'\n'; }
export PATH="$TMP/bin:$PATH"
export FLEET_DEPLOY_HOME="$TMP/deploy"
# The extracted block references $_lock_helper, declared ABOVE it in the real
# function — declare it here so the block resolves it the same way.
_lock_helper="${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock"

# EUID is read-only in bash, so the block's `[[ $EUID -eq 0 ]]` branch can't
# be forced from the harness directly. Substitute a TEST_EUID override into
# the EXTRACTED COPY only (default: real EUID, so a non-root run keeps the
# sudo branch). The token loop above still pins the REAL block's `$EUID -eq 0`
# and `bash "$_lock_helper" unlock` text, so script drift fails the test.
export TEST_EUID="${TEST_EUID:-$EUID}"
block_test="$(printf '%s' "$block" | sed 's/\$EUID -eq 0/$TEST_EUID -eq 0/g')"
if [[ "$block_test" == "$block" ]]; then
  bad "EUID substitution failed — the real block no longer matches \$EUID -eq 0"
fi

# Wrap the extracted (EUID-substituted) block in a function so `local` and
# `return` work. The block assumes warn() and _lock_helper are in scope.
eval "$(printf 'unlock_branch() {\n%s\n}' "$block_test")"

# ── Case 1: branch 1 (command -v resolves), sudo FAILS ─────────────────
WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=1; export STUB_SUDO_ERR="sudo: a password is required"
: > "$TMP/sudo.argv"   # reset recorded argv
if unlock_branch; then rc=0; else rc=$?; fi
if [[ "$rc" -ne 0 ]]; then bad "case 1: unlock_branch aborted (rc=$rc) — execution must continue"; else note "case 1: execution continues after unlock failure"; fi
if [[ "$WARN_LOG" != *"sudo: a password is required"* ]]; then bad "case 1: warning missing captured sudo stderr — got: ${WARN_LOG:-<empty>}"; else note "case 1: warning carries the captured stderr"; fi
if [[ "$WARN_LOG" != *"hermes-plugin-lock"* ]]; then bad "case 1: warning lacks remediation/hint text"; else note "case 1: warning includes remediation hint"; fi
if ! grep -qF -- "-n hermes-plugin-lock unlock --fleet-update" "$TMP/sudo.argv"; then bad "case 1: sudo not invoked with the unlock command — got: $(cat "$TMP/sudo.argv")"; else note "case 1: sudo invoked with 'hermes-plugin-lock unlock --fleet-update' (bare name; sudo resolves via its own PATH)"; fi

# ── Case 2: branch 1, sudo SUCCEEDS → silent ───────────────────────────
WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=0; export STUB_SUDO_ERR=""
if unlock_branch >"$TMP/case2.out" 2>"$TMP/case2.err"; then rc=0; else rc=$?; fi
if [[ "$rc" -ne 0 ]]; then bad "case 2: success path returned non-zero"; else note "case 2: success returns 0"; fi
if [[ -n "$WARN_LOG" ]]; then bad "case 2: warning emitted on success — got: $WARN_LOG"; else note "case 2: success is silent (no warning)"; fi
# The stub writes 'UNLOCKED: ...' to stdout on success — the real block must
# discard it (>/dev/null), and must not leak stderr. Assert both streams empty.
if [[ -s "$TMP/case2.out" || -s "$TMP/case2.err" ]]; then bad "case 2: success leaked output (stdout: $(cat "$TMP/case2.out"), stderr: $(cat "$TMP/case2.err"))"; else note "case 2: success discards helper stdout confirmation, no stderr leak"; fi

# ── Case 3: branch 2 (fallback helper), sudo FAILS ──────────────────────
# Hide branch 1: PATH must contain NO hermes-plugin-lock (the real one
# lives in /usr/local/sbin, so removing the fake isn't enough). Build a
# PATH with only the stub sudo, forcing `command -v hermes-plugin-lock`
# to fail and the `elif [[ -f "$_lock_helper" ]]` fallback to run.
mkdir -p "$TMP/path3"; cp "$TMP/bin/sudo" "$TMP/path3/sudo"
export PATH="$TMP/path3:/usr/bin:/bin"
WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=1; export STUB_SUDO_ERR="sudo: a password is required"
: > "$TMP/sudo.argv"
if unlock_branch; then rc=0; else rc=$?; fi
if [[ "$rc" -ne 0 ]]; then bad "case 3: fallback branch aborted (rc=$rc)"; else note "case 3: fallback branch continues after failure"; fi
if [[ "$WARN_LOG" != *"sudo: a password is required"* ]]; then bad "case 3: fallback warning missing captured stderr — got: ${WARN_LOG:-<empty>}"; else note "case 3: fallback warning carries the captured stderr"; fi
if [[ "$WARN_LOG" != *"$_lock_helper"* ]]; then bad "case 3: fallback warning lacks helper path — got: ${WARN_LOG:-<empty>}"; else note "case 3: fallback warning names the helper"; fi
if ! grep -qF "$_lock_helper unlock --fleet-update" "$TMP/sudo.argv"; then bad "case 3: sudo not invoked with the fallback helper — got: $(cat "$TMP/sudo.argv")"; else note "case 3: sudo invoked with FLEET_DEPLOY_HOME fallback helper"; fi

# ── Case 4: Site A (copy_file), command -v resolves, sudo FAILS ────────
# Restore the full PATH (fake hermes-plugin-lock back in play).
export PATH="$TMP/bin:$PATH"
# Extract the copy_file unlock block: from the P1-A hardening comment through
# the `fi` closing the `if !` (8-space indent). Self-contained statement list.
block_a="$(awk '
  /# P1-A hardening: route exclusively/ {on=1}
  on {print}
  on && /^        fi$/ {exit}
' "$SCRIPT")"
if [[ -z "$block_a" ]]; then
  bad "could not extract copy_file unlock block (Site A) from $SCRIPT"
else
  for tok in 'local _lock_bin' '2>&1 >/dev/null' 'warn' 'echo /usr/local/sbin/hermes-plugin-lock'; do
    if ! grep -qF -- "$tok" <<<"$block_a"; then
      bad "Site A block missing load-bearing token: $tok (script drifted?)"
    fi
  done
  eval "$(printf 'unlock_copy_branch() {\n%s\n}' "$block_a")"
  WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=1; export STUB_SUDO_ERR="sudo: a password is required"
  : > "$TMP/sudo.argv"
  if unlock_copy_branch; then rc=0; else rc=$?; fi
  if [[ "$rc" -ne 0 ]]; then bad "case 4: Site A aborted (rc=$rc) — execution must continue"; else note "case 4: Site A continues after unlock failure"; fi
  if [[ "$WARN_LOG" != *"sudo: a password is required"* ]]; then bad "case 4: Site A warning missing captured stderr — got: ${WARN_LOG:-<empty>}"; else note "case 4: Site A warning carries the captured stderr"; fi
  if [[ "$WARN_LOG" != *"hermes-plugin-lock"* ]]; then bad "case 4: Site A warning lacks remediation/hint text"; else note "case 4: Site A warning includes remediation hint"; fi
  if ! grep -qF "$TMP/bin/hermes-plugin-lock unlock --fleet-update" "$TMP/sudo.argv"; then bad "case 4: Site A sudo not invoked with the PATH-resolved helper — got: $(cat "$TMP/sudo.argv")"; else note "case 4: Site A sudo invoked with PATH-resolved helper"; fi
  # Site A success: silent.
  WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=0; export STUB_SUDO_ERR=""
  if unlock_copy_branch >"$TMP/case4b.out" 2>"$TMP/case4b.err"; then rc=0; else rc=$?; fi
  if [[ "$rc" -ne 0 ]]; then bad "case 4b: Site A success returned non-zero"; else note "case 4b: Site A success returns 0"; fi
  if [[ -n "$WARN_LOG" ]]; then bad "case 4b: Site A warning on success — got: $WARN_LOG"; else note "case 4b: Site A success is silent"; fi
  if [[ -s "$TMP/case4b.out" || -s "$TMP/case4b.err" ]]; then bad "case 4b: Site A success leaked output (stdout: $(cat "$TMP/case4b.out"), stderr: $(cat "$TMP/case4b.err"))"; else note "case 4b: Site A success discards helper stdout confirmation, no stderr leak"; fi
  # Site A fallback: PATH WITHOUT hermes-plugin-lock → `command -v` fails, the
  # `|| echo /usr/local/sbin/hermes-plugin-lock` fallback must resolve, and the
  # unlock must run against the absolute helper path. Failure → warning +
  # continue; success → silent.
  export PATH="$TMP/path3:/usr/bin:/bin"
  WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=1; export STUB_SUDO_ERR="sudo: a password is required"
  : > "$TMP/sudo.argv"
  if unlock_copy_branch; then rc=0; else rc=$?; fi
  if [[ "$rc" -ne 0 ]]; then bad "case 4c: Site A fallback aborted (rc=$rc) — execution must continue"; else note "case 4c: Site A fallback continues after unlock failure"; fi
  if [[ "$WARN_LOG" != *"sudo: a password is required"* ]]; then bad "case 4c: Site A fallback warning missing captured stderr — got: ${WARN_LOG:-<empty>}"; else note "case 4c: Site A fallback warning carries the captured stderr"; fi
  if [[ "$WARN_LOG" != *"hermes-plugin-lock"* ]]; then bad "case 4c: Site A fallback warning lacks helper name — got: ${WARN_LOG:-<empty>}"; else note "case 4c: Site A fallback warning names the helper"; fi
  if ! grep -qF "/usr/local/sbin/hermes-plugin-lock unlock --fleet-update" "$TMP/sudo.argv"; then bad "case 4c: Site A sudo not invoked with the absolute fallback helper — got: $(cat "$TMP/sudo.argv")"; else note "case 4c: Site A sudo invoked with /usr/local/sbin/hermes-plugin-lock fallback"; fi
  WARN_LOG=""; export TEST_EUID=1000; export STUB_SUDO_RC=0; export STUB_SUDO_ERR=""
  if unlock_copy_branch >"$TMP/case4d.out" 2>"$TMP/case4d.err"; then rc=0; else rc=$?; fi
  if [[ "$rc" -ne 0 ]]; then bad "case 4d: Site A fallback success returned non-zero"; else note "case 4d: Site A fallback success returns 0"; fi
  if [[ -n "$WARN_LOG" ]]; then bad "case 4d: Site A fallback warning on success — got: $WARN_LOG"; else note "case 4d: Site A fallback success is silent"; fi
  if [[ -s "$TMP/case4d.out" || -s "$TMP/case4d.err" ]]; then bad "case 4d: Site A fallback success leaked output (stdout: $(cat "$TMP/case4d.out"), stderr: $(cat "$TMP/case4d.err"))"; else note "case 4d: Site A fallback success discards helper stdout confirmation, no stderr leak"; fi
fi

# ── Case 5: root branch (EUID 0), helper FAILS → warning + continue ────
# Branch 2's root path: `bash "$_lock_helper" unlock` fails with helper stderr.
export PATH="$TMP/path3:/usr/bin:/bin"   # no hermes-plugin-lock on PATH → elif
WARN_LOG=""; export TEST_EUID=0; export STUB_HELPER_RC=1; export STUB_HELPER_ERR="helper: unlock failed"
if unlock_branch; then rc=0; else rc=$?; fi
if [[ "$rc" -ne 0 ]]; then bad "case 5: root branch aborted (rc=$rc) — execution must continue"; else note "case 5: root branch continues after helper failure"; fi
if [[ "$WARN_LOG" != *"helper: unlock failed"* ]]; then bad "case 5: root warning missing captured helper stderr — got: ${WARN_LOG:-<empty>}"; else note "case 5: root warning carries the captured stderr"; fi
if [[ "$WARN_LOG" != *"$_lock_helper"* ]]; then bad "case 5: root warning lacks helper path"; else note "case 5: root warning names the helper"; fi

# ── Case 5b: root branch (EUID 0), helper SUCCEEDS → silent ────────────
WARN_LOG=""; export TEST_EUID=0; export STUB_HELPER_RC=0; export STUB_HELPER_ERR=""
if unlock_branch >"$TMP/case5b.out" 2>"$TMP/case5b.err"; then rc=0; else rc=$?; fi
if [[ "$rc" -ne 0 ]]; then bad "case 5b: root success returned non-zero"; else note "case 5b: root success returns 0"; fi
if [[ -n "$WARN_LOG" ]]; then bad "case 5b: root warning on success — got: $WARN_LOG"; else note "case 5b: root success is silent"; fi
if [[ -s "$TMP/case5b.out" || -s "$TMP/case5b.err" ]]; then bad "case 5b: root success leaked output (stdout: $(cat "$TMP/case5b.out"), stderr: $(cat "$TMP/case5b.err"))"; else note "case 5b: root success discards helper stdout confirmation, no stderr leak"; fi

echo ""
echo "━━━ unlock-surfaces-error test: ${PASS} pass, ${FAIL} fail ━━━"
[[ "$FAIL" -eq 0 ]]
