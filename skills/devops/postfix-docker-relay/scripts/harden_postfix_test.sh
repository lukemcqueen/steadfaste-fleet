#!/usr/bin/env bash
#
# harden_postfix_test.sh — hermetic test for harden-postfix.sh.
# Fakes docker / ip / openssl / dig / postconf / postmap / postfix / ss / ufw /
# systemctl via the HARDEN_* seam. No root, docker or postfix needed.
#
# Run: bash scripts/harden_postfix_test.sh
#
set -u

SCRIPT="$(cd "$(dirname "$0")" && pwd)/harden-postfix.sh"
PASS=0; FAIL=0
ok()    { PASS=$((PASS + 1)); printf 'ok   - %s\n' "$1"; }
bad()   { FAIL=$((FAIL + 1)); printf 'FAIL - %s\n' "$1"; }
check() { local n="$1"; shift; if "$@"; then ok "$n"; else bad "$n"; fi }
has()   { grep -qxF -- "$1" "$2"; }          # exact whole-line match
hasnt() { ! grep -qxF -- "$1" "$2"; }
said()  { grep -qF -- "$1" <<< "$OUT"; }     # output contains text

fake() { cat > "$FAKEBIN/$1"; chmod +x "$FAKEBIN/$1"; }

# Fresh fake toolchain. Behaviour knobs are files in $FAKEBIN read at runtime:
#   gateways         "<netid> <gateway>" lines ("<netid> FAIL" = inspect error)
#   hostaddrs        IPv4 addresses present on the host (ip -4 -o addr)
#   mx.<domain>      dig +short MX output
#   tls.<mx>         ok | noverify | fail   (default fail)
#   ss.out           ss -tln output; ss.out.1 (if present) is used for the 1st call only
#   ufw.status       ufw status output
#   postfix.running  present = postfix status succeeds
#   <cmd>.fail       postfix <cmd> fails (check, start, reload, ...)
setup() {
  FAKEBIN="$(mktemp -d)"; CONF_DIR="$(mktemp -d)"
  export FAKEBIN CONF_DIR
  printf 'myhostname = apphost\ninet_interfaces = all\n' > "$CONF_DIR/main.cf"
  cp "$CONF_DIR/main.cf" "$FAKEBIN/main.cf.orig"
  printf 'n1 172.20.0.1\nn2 172.18.0.1\nn3 FAIL\n' > "$FAKEBIN/gateways"
  printf '127.0.0.1\n172.20.0.1\n172.18.0.1\n192.168.16.1\n' > "$FAKEBIN/hostaddrs"
  printf 'Status: active\n' > "$FAKEBIN/ufw.status"
  touch "$FAKEBIN/postfix.running" "$FAKEBIN/ca.crt"
  listeners 127.0.0.1 172.18.0.1 172.20.0.1

  # shellcheck disable=SC2016
  fake docker <<'EOF'
#!/usr/bin/env bash
[ "$1" = network ] || exit 0
case "$2" in
  ls) echo "$*" >> "$FAKEBIN/docker.calls"; awk '{print $1}' "$FAKEBIN/gateways" ;;
  inspect) gw="$(awk -v n="$3" '$1==n{print $2}' "$FAKEBIN/gateways")"
           [ "$gw" = FAIL ] && { echo "Error response from daemon: boom" >&2; exit 1; }
           printf '%s \n' "$gw" ;;
esac
EOF
  # shellcheck disable=SC2016
  fake ip <<'EOF'
#!/usr/bin/env bash
i=1; while read -r a; do echo "$i: if$i    inet $a/16 brd x scope global if$i"; i=$((i+1)); done < "$FAKEBIN/hostaddrs"
EOF
  # postconf over a "k = v" main.cf with replace semantics (so reruns are real).
  # shellcheck disable=SC2016
  fake postconf <<'EOF'
#!/usr/bin/env bash
F="$CONF_DIR/main.cf"
get() { awk -v k="$1" 'index($0, k " = ")==1 {v=substr($0, length(k)+4)} END{print v}' "$F"; }
case "$1" in
  -h) get "$2" ;;
  -e) k="${2%% = *}"; grep -v "^$k = " "$F" > "$F.tmp"; mv "$F.tmp" "$F"; printf '%s\n' "$2" >> "$F" ;;
  -n) shift; for k in "$@"; do v="$(get "$k")"; [ -n "$v" ] && printf '%s = %s\n' "$k" "$v"; done ;;
esac
exit 0
EOF
  # shellcheck disable=SC2016
  fake postmap <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$FAKEBIN/postmap.calls"
EOF
  # shellcheck disable=SC2016
  fake postfix <<'EOF'
#!/usr/bin/env bash
echo "$1" >> "$FAKEBIN/postfix.calls"
[ -e "$FAKEBIN/$1.fail" ] && exit 1
[ "$1" = status ] && { [ -e "$FAKEBIN/postfix.running" ]; exit; }
exit 0
EOF
  # shellcheck disable=SC2016
  fake systemctl <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$FAKEBIN/systemctl.calls"
EOF
  # shellcheck disable=SC2016
  fake ss <<'EOF'
#!/usr/bin/env bash
if [ -f "$FAKEBIN/ss.out.1" ]; then cat "$FAKEBIN/ss.out.1"; rm "$FAKEBIN/ss.out.1"; else cat "$FAKEBIN/ss.out"; fi
EOF
  # shellcheck disable=SC2016
  fake ufw <<'EOF'
#!/usr/bin/env bash
case "$1" in
  status) cat "$FAKEBIN/ufw.status" ;;
  allow)  echo "$*" >> "$FAKEBIN/ufw.calls" ;;
esac
EOF
  # shellcheck disable=SC2016
  fake dig <<'EOF'
#!/usr/bin/env bash
f="$FAKEBIN/mx.$3"; [ -f "$f" ] && cat "$f"; exit 0
EOF
  # Real openssl 3.0 behaviour (measured against a server that refuses
  # STARTTLS): it prints "Verify return code: 0 (ok)" AND exits 1. The fake's
  # fail case reproduces that, so only the exit-code guard can classify it.
  # shellcheck disable=SC2016
  fake openssl <<'EOF'
#!/usr/bin/env bash
while [ $# -gt 0 ]; do
  case "$1" in -connect) mx="${2%:25}";; -CAfile) echo "$2" >> "$FAKEBIN/openssl.cafile";; esac; shift
done
echo "$mx" >> "$FAKEBIN/openssl.calls"
case "$(cat "$FAKEBIN/tls.$mx" 2>/dev/null)" in
  ok)       printf 'CONNECTED(3)\nVerify return code: 0 (ok)\n' ;;
  noverify) printf 'CONNECTED(3)\nVerify return code: 62 (hostname mismatch)\n' ;;
  *)        printf "CONNECTED(3)\nDidn't find STARTTLS in server response, trying anyway...\nVerify return code: 0 (ok)\n"; exit 1 ;;
esac
EOF
}

listeners() { # listeners <addr>... -> ss.out with LISTEN rows on :25
  { echo "State Recv-Q Send-Q Local-Address:Port Peer-Address:Port"
    for a in "$@"; do echo "LISTEN 0 100 $a:25 0.0.0.0:*"; done
    echo "LISTEN 0 100 0.0.0.0:22 0.0.0.0:*"; } > "$FAKEBIN/ss.out"
}

OUT=""
run() { # run [VAR=value ...] — extra env for this run
  OUT="$(env HARDEN_DOCKER="$FAKEBIN/docker" HARDEN_IP="$FAKEBIN/ip" HARDEN_OPENSSL="$FAKEBIN/openssl" \
    HARDEN_DIG="$FAKEBIN/dig" HARDEN_POSTCONF="$FAKEBIN/postconf" \
    HARDEN_POSTMAP="$FAKEBIN/postmap" HARDEN_POSTFIX="$FAKEBIN/postfix" \
    HARDEN_SYSTEMCTL="$FAKEBIN/systemctl" HARDEN_SYSTEMD_RUN="$FAKEBIN/no-systemd" \
    HARDEN_SYSTEMD_ETC="$FAKEBIN/etc-systemd" HARDEN_SS="$FAKEBIN/ss" \
    HARDEN_UFW="$FAKEBIN/ufw" HARDEN_CONF_DIR="$CONF_DIR" \
    HARDEN_SKIP_ROOT_CHECK=1 HARDEN_LISTEN_RETRIES=1 RELAY_CA_FILE="$FAKEBIN/ca.crt" \
    RELAY_NO_REPLY=no-reply@example.org RELAY_OPERATOR_EMAIL=ops@example.org \
    "$@" bash "$SCRIPT" 2>&1)"
}
MC() { echo "$CONF_DIR/main.cf"; }
unchanged() { cmp -s "$CONF_DIR/main.cf" "$FAKEBIN/main.cf.orig"; }
nobackup()  { ! compgen -G "$CONF_DIR/main.cf.bak.*" >/dev/null; }

echo "== 1: happy path, first run (verified domain, restart on inet change) =="
setup
printf '10 mx1.example.org.\n20 mx2.example.org.\n' > "$FAKEBIN/mx.example.org"
echo ok > "$FAKEBIN/tls.mx1.example.org"; echo ok > "$FAKEBIN/tls.mx2.example.org"
if run RELAY_TLS_DOMAINS=example.org; then ok "exit 0"; else bad "exit 0 (got non-zero)"; echo "$OUT"; fi
check "inet_interfaces = loopback + gateways (broken net skipped)" has 'inet_interfaces = 127.0.0.1 172.18.0.1 172.20.0.1' "$(MC)"
check "only bridge networks listed"       grep -q -- '--filter driver=bridge' "$FAKEBIN/docker.calls"
check "mynetworks = loopback + subnets"   has 'mynetworks = 127.0.0.0/8 [::1]/128 172.16.0.0/12' "$(MC)"
check "relay restrictions"                has 'smtpd_relay_restrictions = permit_mynetworks, defer_unauth_destination' "$(MC)"
check "SASL off"                          has 'smtpd_sasl_auth_enable = no' "$(MC)"
check "VRFY off"                          has 'disable_vrfy_command = yes' "$(MC)"
# shellcheck disable=SC2016
check "banner keeps literal \$myhostname" has 'smtpd_banner = $myhostname ESMTP' "$(MC)"
check "global TLS stays may"              has 'smtp_tls_security_level = may' "$(MC)"
check "CAfile set (read before chroot)"   has "smtp_tls_CAfile = $FAKEBIN/ca.crt" "$(MC)"
check "probe used the SAME CA file"       has "$FAKEBIN/ca.crt" "$FAKEBIN/openssl.cafile"
check "policy map wired (default hash)"   has "smtp_tls_policy_maps = hash:$CONF_DIR/tls_policy" "$(MC)"
check "example.org -> verify"             has 'example.org verify' "$CONF_DIR/tls_policy"
check "both MXes probed"                  [ "$(sort "$FAKEBIN/openssl.calls" | tr '\n' ' ')" = "mx1.example.org mx2.example.org " ]
check "error notices -> operator"         has 'error_notice_recipient = ops@example.org' "$(MC)"
check "bounce notices -> operator"        has 'bounce_notice_recipient = ops@example.org' "$(MC)"
check "generic map @apphost -> no-reply"  has '@apphost no-reply@example.org' "$CONF_DIR/generic"
check "both maps postmapped"              [ "$(wc -l < "$FAKEBIN/postmap.calls" | tr -d ' ')" = 2 ]
check "ufw rule per subnet"               has 'allow from 172.16.0.0/12 to any port 25 proto tcp' "$FAKEBIN/ufw.calls"
check "postfix check ran"                 has check "$FAKEBIN/postfix.calls"
check "inet changed -> stop+start"        bash -c "grep -qx stop '$FAKEBIN/postfix.calls' && grep -qx start '$FAKEBIN/postfix.calls'"
check "inet changed -> no reload"         hasnt reload "$FAKEBIN/postfix.calls"
check "main.cf backed up"                 compgen -G "$CONF_DIR/main.cf.bak.*" >/dev/null
check "no systemd -> no drop-in"          [ ! -e "$FAKEBIN/etc-systemd" ]
check "inspect failure surfaced (not swallowed)" said 'inspect failed for n3'

echo "== 2: idempotent re-run -> reload, no restart, same config =="
BEFORE="$(sort "$(MC)")"; : > "$FAKEBIN/postfix.calls"; : > "$FAKEBIN/ufw.calls"
run RELAY_TLS_DOMAINS=example.org
check "re-run exit 0"                     [ $? -eq 0 ]
check "re-run reloads"                    has reload "$FAKEBIN/postfix.calls"
check "re-run does not restart"           hasnt stop "$FAKEBIN/postfix.calls"
check "config unchanged (same settings)"  [ "$(sort "$(MC)")" = "$BEFORE" ]
check "policy map not duplicated"         [ "$(grep -c '^example.org ' "$CONF_DIR/tls_policy")" = 1 ]

echo "== 3: mixed verify/noverify -> encrypt =="
setup
printf '10 a.example.org.\n20 b.example.org.\n' > "$FAKEBIN/mx.example.org"
echo ok > "$FAKEBIN/tls.a.example.org"; echo noverify > "$FAKEBIN/tls.b.example.org"
run RELAY_TLS_DOMAINS=example.org
check "exit 0"                            [ $? -eq 0 ]
check "mixed verify/noverify -> encrypt"  has 'example.org encrypt' "$CONF_DIR/tls_policy"

echo "== 4: STARTTLS fails (openssl prints 'Verify 0 (ok)' + exits 1) -> abort, NO change =="
setup; printf '10 mx.plain.test.\n' > "$FAKEBIN/mx.plain.test"
if run RELAY_TLS_DOMAINS=plain.test; then bad "expected non-zero exit"; else ok "non-zero exit"; fi
check "main.cf untouched"                 unchanged
check "no backup made (aborted before writes)" nobackup
check "postfix not touched"               [ ! -e "$FAKEBIN/postfix.calls" ]
check "explains + names the override"     said 'RELAY_TLS_ALLOW_MAY=1'

echo "== 5: same, with RELAY_TLS_ALLOW_MAY=1 -> applied, domain left at may =="
setup; printf '10 mx.plain.test.\n' > "$FAKEBIN/mx.plain.test"
run RELAY_TLS_DOMAINS=plain.test RELAY_TLS_ALLOW_MAY=1
check "exit 0"                            [ $? -eq 0 ]
check "domain NOT mandated (not verify!)" bash -c "! grep -q '^plain.test ' '$CONF_DIR/tls_policy'"
check "warned"                            said "plain.test: an MX did not complete STARTTLS"

echo "== 6: no MX record -> probe the domain itself =="
setup; echo ok > "$FAKEBIN/tls.nomx.test"
run RELAY_TLS_DOMAINS=nomx.test
check "A-record fallback probed + verify" has 'nomx.test verify' "$CONF_DIR/tls_policy"

echo "== 7: gateways: outside subnets / not on host -> skipped; none left -> abort =="
setup; printf 'n1 192.168.0.1\nn2 172.25.0.1\n' > "$FAKEBIN/gateways"   # 172.25.0.1 not in hostaddrs
if run; then bad "expected non-zero exit"; else ok "non-zero exit"; fi
check "main.cf untouched"                 unchanged
check "out-of-subnet gateway warned"      said 'gateway 192.168.0.1 is outside'
check "non-host gateway warned"           said 'gateway 172.25.0.1 is not an address on this host'

echo "== 8: extra subnet via RELAY_DOCKER_SUBNETS =="
setup; printf 'n1 172.20.0.1\nn2 192.168.16.1\n' > "$FAKEBIN/gateways"; listeners 127.0.0.1 172.20.0.1 192.168.16.1
run RELAY_DOCKER_SUBNETS="172.16.0.0/12 192.168.16.0/20"
check "exit 0"                            [ $? -eq 0 ]
check "both gateways listened on"         has 'inet_interfaces = 127.0.0.1 172.20.0.1 192.168.16.1' "$(MC)"
check "ufw rule for second subnet"        has 'allow from 192.168.16.0/20 to any port 25 proto tcp' "$FAKEBIN/ufw.calls"

echo "== 9: input validation -> refuse before any change, with the reason =="
setup
run RELAY_NO_REPLY=;                   check "missing RELAY_NO_REPLY refused"  said 'RELAY_NO_REPLY must be an address'
run RELAY_DOCKER_SUBNETS=172.16.0.0;   check "CIDR without /bits refused"      said "'172.16.0.0' is not an IPv4 CIDR"
run RELAY_DOCKER_SUBNETS=10.0.0.0/33;  check "/33 refused"                     said "'10.0.0.0/33' is not an IPv4 CIDR"
run HARDEN_LISTEN_RETRIES=x;           check "non-numeric retries refused"     said 'HARDEN_LISTEN_RETRIES must be 1-99'
run RELAY_TLS_DOMAINS=a.test RELAY_CA_FILE=/nonexistent; check "missing CA bundle refused" said 'CA bundle /nonexistent not readable'
check "main.cf untouched after refusals"  unchanged
check "no backup after refusals"          nobackup

echo "== 10: myhostname == mail domain -> refuse (generic map would rewrite all mail) =="
setup; printf 'myhostname = example.org\n' > "$(MC)"
run; check "refused with reason"          said 'refusing to map @example.org'
check "no generic map written"            [ ! -e "$CONF_DIR/generic" ]

echo "== 11: listener missing after apply -> exit 1, main.cf RESTORED, postfix restarted on it =="
setup; listeners 127.0.0.1 172.20.0.1
if run; then bad "expected non-zero exit"; else ok "non-zero exit"; fi
check "names the missing gateway"         said 'bridge gateway(s): 172.18.0.1'
check "main.cf restored to original"      unchanged
check "restart after restore"             [ "$(grep -cx start "$FAKEBIN/postfix.calls")" = 2 ]
check "says it restored"                  said 'restored: postfix is running on the previous config'

echo "== 12: listener appears on the 2nd check -> retry succeeds =="
setup; listeners 127.0.0.1 172.20.0.1; cp "$FAKEBIN/ss.out" "$FAKEBIN/ss.out.1"
listeners 127.0.0.1 172.18.0.1 172.20.0.1
run HARDEN_LISTEN_RETRIES=3
check "exit 0 after retry"                [ $? -eq 0 ]
check "really re-checked (1st ss consumed)" [ ! -e "$FAKEBIN/ss.out.1" ]
check "config applied, not restored"      has 'inet_interfaces = 127.0.0.1 172.18.0.1 172.20.0.1' "$(MC)"
check "no restore happened"               bash -c "! grep -qF 'restoring' <<< \"\$1\"" _ "$OUT"

echo "== 13: :25 on anything but loopback+bridges -> exit 1 + restore =="
for addr in 0.0.0.0 '[::]' '*' 203.0.113.7; do
  setup; listeners 127.0.0.1 172.18.0.1 172.20.0.1 "$addr"
  if run; then bad "$addr: expected non-zero exit"; else ok "$addr: non-zero exit"; fi
  check "$addr: named as unexpected"      said "$addr:25"
  check "$addr: main.cf restored"         unchanged
done
setup; listeners 127.0.0.1 '[::1]' 172.18.0.1 172.20.0.1
run; check "[::1] loopback is allowed"    [ $? -eq 0 ]

echo "== 14: postfix check fails -> no apply, restored =="
setup; touch "$FAKEBIN/check.fail"
if run; then bad "expected non-zero exit"; else ok "non-zero exit"; fi
check "never reloaded"                    hasnt reload "$FAKEBIN/postfix.calls"
check "main.cf restored"                  unchanged

echo "== 15: postmap fails mid-run -> restored =="
setup; printf '#!/usr/bin/env bash\nexit 1\n' > "$FAKEBIN/postmap"
if run; then bad "expected non-zero exit"; else ok "non-zero exit"; fi
check "main.cf restored"                  unchanged

echo "== 16: systemd host -> drop-ins, daemon-reload, systemctl restart =="
setup; mkdir "$FAKEBIN/no-systemd"     # HARDEN_SYSTEMD_RUN now exists => systemd host
run
check "exit 0"                            [ $? -eq 0 ]
check "drop-in for postfix@-"             grep -q 'After=docker.service' "$FAKEBIN/etc-systemd/postfix@-.service.d/10-after-docker.conf"
check "drop-in for postfix.service"       grep -q 'After=docker.service' "$FAKEBIN/etc-systemd/postfix.service.d/10-after-docker.conf"
check "daemon-reload"                     has daemon-reload "$FAKEBIN/systemctl.calls"
check "restart via systemctl"             has 'restart postfix' "$FAKEBIN/systemctl.calls"
check "no out-of-band postfix stop"       hasnt stop "$FAKEBIN/postfix.calls"

echo "== 17: postfix not running -> start; ufw inactive -> no rule =="
setup; rm "$FAKEBIN/postfix.running"; printf 'Status: inactive\n' > "$FAKEBIN/ufw.status"
run
check "exit 0"                            [ $? -eq 0 ]
check "started"                           has start "$FAKEBIN/postfix.calls"
check "no ufw rule"                       [ ! -e "$FAKEBIN/ufw.calls" ]

echo "== 18: default_database_type lmdb (no Berkeley DB) -> lmdb maps =="
setup; echo 'default_database_type = lmdb' >> "$(MC)"
run
check "exit 0"                            [ $? -eq 0 ]
check "policy map uses lmdb"              has "smtp_tls_policy_maps = lmdb:$CONF_DIR/tls_policy" "$(MC)"
check "postmap called with lmdb"          grep -q "^lmdb:$CONF_DIR/generic$" "$FAKEBIN/postmap.calls"

echo
printf 'PASS=%d FAIL=%d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
