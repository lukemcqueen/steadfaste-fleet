#!/usr/bin/env bash
# verify-fleet-htpasswd-deploy.sh — real-sudo check of the htpasswd deploy
# helper and its sudoers rules on a Linux host. The unit tests shadow id/chown
# and cannot prove the sudoers rule, real root ownership, or nginx acceptance;
# this does.
#
# Run as the FLEET USER (not root) after fleet-update has deployed the helper:
#   bash ops/scripts/verify-fleet-htpasswd-deploy.sh
# Needs passwordless sudo for the rules under test, /var/lib/fleet-htpasswd
# owned by you with mode 0700/0750, and openssl. The destination file is
# backed up first and restored on exit. Exit 0 = all checks passed;
# 1 = a check failed; 2 = cannot run here (not Linux, missing prerequisite).
set -u

HELPER=/usr/local/sbin/fleet-htpasswd-deploy
STAGE_DIR="${FLEET_HTPASSWD_STAGE_DIR:-/var/lib/fleet-htpasswd}"
DEST=/etc/nginx/.hermes-htpasswd
STAGED="$STAGE_DIR/htpasswd"
FAILS=0

pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1"; FAILS=$((FAILS + 1)); }
skip() { printf 'SKIP  %s\n' "$1"; }
cannot() { printf 'CANNOT RUN: %s\n' "$1" >&2; exit 2; }

[ "$(uname -s)" = "Linux" ] || cannot "Linux only (real root, real sudoers); this is $(uname -s)"
[ "$(id -u)" -ne 0 ] || cannot "run as the fleet user, not root: the sudoers rule is part of what is tested"
command -v openssl >/dev/null 2>&1 || cannot "openssl is required to make an apr1 hash"
sudo -n true 2>/dev/null || cannot "passwordless sudo is required"
[ -d "$STAGE_DIR" ] && [ -O "$STAGE_DIR" ] ||
  cannot "$STAGE_DIR must exist and be owned by $(id -un) (mode 0700 or 0750)"

BACKUP=$(mktemp)
HAD_DEST=0
if sudo -n test -e "$DEST"; then
  HAD_DEST=1
  # shellcheck disable=SC2024  # the redirect is meant to be written as the invoking user
  sudo -n cat "$DEST" >"$BACKUP.tmp" || cannot "cannot back up $DEST; refusing to touch it"
  mv "$BACKUP.tmp" "$BACKUP"
fi
# shellcheck disable=SC2329  # invoked via trap
restore() {
  local rc=0
  rm -f "$STAGED" "$STAGE_DIR/htpasswd.hardlink" "$BACKUP.tmp"
  if [ "$HAD_DEST" -eq 1 ]; then
    sudo -n cp "$BACKUP" "$DEST" || rc=1
    [ "$rc" -eq 0 ] && [ "$(dest_sum)" = "$(sha256sum "$BACKUP" | cut -d' ' -f1)" ] || rc=1
  else
    sudo -n rm -f "$DEST" || rc=1
  fi
  if [ "$rc" -ne 0 ]; then
    echo "!!! RESTORE FAILED: $DEST may still hold the test user 'verifyuser'. Original is in $BACKUP; restore it by hand." >&2
    exit 3
  fi
  rm -f "$BACKUP"
}
trap restore EXIT

dest_sum() { sudo -n sha256sum "$DEST" 2>/dev/null | cut -d' ' -f1; }
dest_stat() { sudo -n stat -c '%U:%G %a' "$DEST" 2>/dev/null; }
good_line() { printf 'verifyuser:%s\n' "$(openssl passwd -apr1 'S3cret-pass')"; }
stage_good() {
  rm -f "$STAGED"
  good_line >"$STAGED"
  chmod 0600 "$STAGED"
}

# expect_refused <label> <args...>: helper must exit non-zero and leave DEST alone
expect_refused() {
  local label=$1
  shift
  local before after
  before=$(dest_sum)
  if sudo -n "$HELPER" "$@" >/dev/null 2>&1; then
    fail "refused: $label (helper succeeded)"
  else
    after=$(dest_sum)
    if [ "$before" = "$after" ]; then pass "refused: $label"; else fail "refused: $label (dest changed)"; fi
  fi
}

echo "== 1. helper and sudoers =="
if [ "$(stat -c '%U:%G %a' "$HELPER" 2>/dev/null)" = "root:root 755" ]; then
  pass "helper installed root:root 0755"
else
  fail "helper missing or wrong owner/mode: $(stat -c '%U:%G %a' "$HELPER" 2>&1)"
fi
if sudo -n visudo -c >/dev/null 2>&1; then pass "visudo -c"; else fail "visudo -c"; fi
if sudo -n -l "$HELPER" >/dev/null 2>&1; then
  pass "sudo allows the helper without a password"
else
  fail "sudo does not allow $HELPER"
fi
if sudo -n grep -rEq 'cp +/tmp/[^ ]*htpasswd' /etc/sudoers.d/ 2>/dev/null; then
  fail "an old 'cp /tmp/...htpasswd' sudoers rule is still present"
else
  pass "no old cp htpasswd sudoers rule"
fi
if sudo -n -l /bin/journalctl -u vsftpd --no-pager -n 500 >/dev/null 2>&1; then
  pass "bounded journalctl vsftpd is allowed"
else
  fail "bounded journalctl vsftpd is not allowed"
fi
if sudo -n -l /bin/journalctl -u vsftpd -f >/dev/null 2>&1; then
  fail "unbounded 'journalctl -u vsftpd -f' is allowed"
else
  pass "unbounded journalctl vsftpd is refused"
fi
if sudo -n -l /bin/journalctl -u vsftpd --no-pager -n 500 --since 2000-01-01 >/dev/null 2>&1; then
  fail "journalctl with extra arguments is allowed"
else
  pass "journalctl with extra arguments is refused"
fi

echo "== 2. happy path =="
stage_good
if sudo -n "$HELPER" >/dev/null 2>&1; then pass "helper installed a good file"; else fail "helper refused a good file"; fi
st=$(dest_stat)
case "$st" in
  root:root\ *) fail "dest is root:root (nginx workers cannot read it): $st" ;;
  root:*\ 640) pass "dest is root:<group> 0640 ($st)" ;;
  *) fail "dest owner/mode unexpected: $st" ;;
esac
if sudo -n grep -q '^verifyuser:' "$DEST"; then pass "dest holds the staged user"; else fail "dest lacks the staged user"; fi
leftovers=$(sudo -n find "$(dirname "$DEST")" -maxdepth 1 -name '.fleet-htpasswd.*' 2>/dev/null | wc -l)
if [ "$leftovers" -eq 0 ]; then pass "no temp leftovers next to dest"; else fail "$leftovers temp leftover(s) next to dest"; fi
if command -v nginx >/dev/null 2>&1; then
  if sudo -n nginx -t >/dev/null 2>&1; then pass "nginx -t"; else fail "nginx -t"; fi
else
  skip "nginx not installed"
fi

echo "== 3. refusals (dest must stay byte-identical) =="
rm -f "$STAGED"
ln -s /etc/passwd "$STAGED"
expect_refused "symlink"
rm -f "$STAGED"
stage_good
if ln "$STAGED" "$STAGE_DIR/htpasswd.hardlink" 2>/dev/null; then
  expect_refused "hard link"
  rm -f "$STAGE_DIR/htpasswd.hardlink"
else
  skip "hard link (cannot create one here)"
fi
rm -f "$STAGED"
# shellcheck disable=SC2016  # literal $ in a shadow-style hash
printf 'root:$y$j9T$abc$def:19000:0:99999:7:::\n' >"$STAGED"
chmod 0600 "$STAGED"
expect_refused "shadow-style line"
printf 'plainuser:notahash\n' >"$STAGED"
expect_refused "plaintext password"
head -c 70000 /dev/zero | tr '\0' 'a' >"$STAGED"
expect_refused "oversized file"
stage_good
chmod g+w "$STAGED"
expect_refused "group-writable file"
chmod 0600 "$STAGED"
stage_good
expect_refused "extra argument" foo

echo "== 4. group handling =="
stage_good
sudo -n chown root:root "$DEST" 2>/dev/null
if sudo -n "$HELPER" >/dev/null 2>&1; then
  case "$(dest_stat)" in
    root:root\ *) fail "old root:root group was inherited" ;;
    *) pass "root group is not inherited ($(dest_stat))" ;;
  esac
else
  fail "helper failed on an existing root:root dest"
fi
stage_good
before=$(dest_sum)
# The helper honours FLEET_HTPASSWD_GROUP, so with a nonexistent group it must
# refuse with "cannot chown" and leave dest alone. Success is a failure. Tell
# "sudo refused to run env" (cannot test, SKIP) from "the helper refused" (PASS).
if ! sudo -n env true >/dev/null 2>&1; then
  skip "missing group: sudo does not allow 'env', so the override cannot be passed"
else
  out=$(sudo -n env FLEET_HTPASSWD_GROUP=nosuchgroup_verify "$HELPER" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ]; then
    fail "missing group: helper succeeded with a nonexistent group"
  elif ! printf '%s' "$out" | grep -q 'cannot chown'; then
    fail "missing group: helper refused but not for the group (output: $out)"
  elif [ "$before" != "$(dest_sum)" ]; then
    fail "missing group: dest changed"
  else
    pass "missing group is fatal ('cannot chown') and leaves dest untouched"
  fi
fi

echo
if [ "$FAILS" -eq 0 ]; then
  echo "ALL CHECKS PASSED"
  exit 0
fi
echo "$FAILS CHECK(S) FAILED"
exit 1
