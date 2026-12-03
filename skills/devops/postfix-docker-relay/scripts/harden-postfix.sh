#!/usr/bin/env bash
#
# harden-postfix.sh — lock a host Postfix down as an outbound-only relay for
# the host's docker containers. Idempotent; safe to re-run.
#
# NOT for a host that RECEIVES mail (an inbound MX): it removes the public
# listener.
#
# Usage (on the docker host, as root):
#   sudo RELAY_NO_REPLY=no-reply@example.org \
#        RELAY_OPERATOR_EMAIL=ops@example.org \
#        RELAY_TLS_DOMAINS="example.org" \
#        bash harden-postfix.sh
#
# Required:
#   RELAY_NO_REPLY        envelope sender that replaces hostname-derived senders
#   RELAY_OPERATOR_EMAIL  bounce / delivery-problem notices go here
# Optional:
#   RELAY_DOCKER_SUBNETS  space-separated CIDRs trusted to relay
#                         (default: 172.16.0.0/12 — docker's default bridge
#                         pool; narrow it to your real subnets on cloud hosts
#                         where 172.31/16 is also the VPC)
#   RELAY_TLS_DOMAINS     recipient domains whose MX must take TLS. Every MX is
#                         probed live BEFORE any change: all verified -> "verify",
#                         TLS but cert unverified -> "encrypt". A domain whose MX
#                         cannot do STARTTLS from here ABORTS the run (no change)
#                         unless RELAY_TLS_ALLOW_MAY=1, which leaves it at "may".
#   RELAY_CA_FILE         CA bundle for verify (default:
#                         /etc/ssl/certs/ca-certificates.crt). Set as
#                         smtp_tls_CAfile, which postfix reads BEFORE chroot —
#                         CApath is looked up inside the chroot and can fail
#                         there while an openssl probe passes.
#
# What it does:
#   1. inet_interfaces = loopback + docker BRIDGE gateways that are inside
#      RELAY_DOCKER_SUBNETS and actually present on the host. Never public.
#   2. mynetworks = loopback + RELAY_DOCKER_SUBNETS; permit_mynetworks only,
#      SASL off, VRFY off, banner masked.
#   3. Outbound TLS: global "may" (a global "encrypt" defers mail to every MX
#      without STARTTLS — postconf(5): "not an appropriate default for systems
#      delivering mail to the Internet"); mandatory TLS per probed domain via
#      smtp_tls_policy_maps.
#   4. Delivery-problem notices (bounce, 2bounce, error) to the operator.
#   5. ufw: allow RELAY_DOCKER_SUBNETS -> :25 when ufw is active.
#   6. smtp_generic_maps: @<myhostname> -> RELAY_NO_REPLY.
#   7. systemd: drop-in ordering postfix After=docker.service, so the bridge
#      addresses exist when postfix binds at boot (a missing inet_interfaces
#      address takes ALL of postfix down, loopback included).
#   8. Backs up main.cf, runs `postfix check`, RESTARTS if inet_interfaces
#      changed (reload does not rebind), else reloads. Verifies each gateway
#      listener and that :25 listens on nothing else.
#   ANY failure after the backup restores main.cf and restarts postfix on it.
#
# Test seam: binaries, the config dir and the systemd dirs can be overridden
# with HARDEN_* env vars; scripts/harden_postfix_test.sh covers every branch
# without root, docker or postfix.
#
set -u
export LC_ALL=C   # ufw/ss/openssl output is parsed; never localized

log()  { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
warn() { log "WARN: $*" >&2; }
die()  { log "ERROR: $*" >&2; exit 1; }

DOCKER_BIN="${HARDEN_DOCKER:-docker}"
OPENSSL_BIN="${HARDEN_OPENSSL:-openssl}"
DIG_BIN="${HARDEN_DIG:-dig}"
IP_BIN="${HARDEN_IP:-ip}"
POSTCONF_BIN="${HARDEN_POSTCONF:-postconf}"
POSTMAP_BIN="${HARDEN_POSTMAP:-postmap}"
POSTFIX_BIN="${HARDEN_POSTFIX:-postfix}"
SYSTEMCTL_BIN="${HARDEN_SYSTEMCTL:-systemctl}"
SYSTEMD_RUN="${HARDEN_SYSTEMD_RUN:-/run/systemd/system}"
SYSTEMD_ETC="${HARDEN_SYSTEMD_ETC:-/etc/systemd/system}"
SS_BIN="${HARDEN_SS:-ss}"
UFW_BIN="${HARDEN_UFW:-ufw}"
LISTEN_RETRIES="${HARDEN_LISTEN_RETRIES:-5}"

NO_REPLY="${RELAY_NO_REPLY:-}"
OPERATOR="${RELAY_OPERATOR_EMAIL:-}"
SUBNETS="${RELAY_DOCKER_SUBNETS:-172.16.0.0/12}"
TLS_DOMAINS="${RELAY_TLS_DOMAINS:-}"
TLS_ALLOW_MAY="${RELAY_TLS_ALLOW_MAY:-0}"
CA_FILE="${RELAY_CA_FILE:-/etc/ssl/certs/ca-certificates.crt}"

# --- 0. Preconditions: everything here is read-only. --------------------------
is_email() { [[ "$1" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; }
is_ipv4()  { [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; }
is_cidr4() {
  local ip="${1%/*}" bits="${1#*/}"
  [[ "$1" == */* ]] && is_ipv4 "$ip" && [[ "$bits" =~ ^[0-9]{1,2}$ ]] && [ "$bits" -le 32 ]
}
# shellcheck disable=SC2086  # word-splitting on '.' is the point
ip2int() { local IFS=.; set -- $1; echo $(( ($1 << 24) + ($2 << 16) + ($3 << 8) + $4 )); }
in_cidr() { # in_cidr <ip> <cidr>
  local i n bits mask
  i="$(ip2int "$1")"; n="$(ip2int "${2%/*}")"; bits="${2#*/}"
  mask=$(( bits == 0 ? 0 : (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF ))
  [ $(( i & mask )) -eq $(( n & mask )) ]
}

is_email "${NO_REPLY}" || die "RELAY_NO_REPLY must be an address (got '${NO_REPLY}')"
is_email "${OPERATOR}" || die "RELAY_OPERATOR_EMAIL must be an address (got '${OPERATOR}')"
[ -n "${SUBNETS// /}" ] || die "RELAY_DOCKER_SUBNETS is empty"
for s in ${SUBNETS}; do is_cidr4 "$s" || die "RELAY_DOCKER_SUBNETS: '$s' is not an IPv4 CIDR"; done
[[ "${LISTEN_RETRIES}" =~ ^[1-9][0-9]?$ ]] || die "HARDEN_LISTEN_RETRIES must be 1-99 (got '${LISTEN_RETRIES}')"

command -v "${POSTCONF_BIN}" >/dev/null || die "postfix not installed (no ${POSTCONF_BIN})"
command -v "${DOCKER_BIN}"   >/dev/null || die "docker not found — run this on the docker host"
command -v "${SS_BIN}"       >/dev/null || die "${SS_BIN} not found — cannot verify listeners afterwards"
if [ -n "${TLS_DOMAINS// /}" ]; then
  command -v "${DIG_BIN}"     >/dev/null || die "dig not found — needed to probe RELAY_TLS_DOMAINS"
  command -v "${OPENSSL_BIN}" >/dev/null || die "openssl not found — needed to probe RELAY_TLS_DOMAINS"
  [ -r "${CA_FILE}" ] || die "CA bundle ${CA_FILE} not readable — set RELAY_CA_FILE"
fi
if [ "${HARDEN_SKIP_ROOT_CHECK:-0}" != 1 ]; then
  [ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"
fi
HAS_SYSTEMD=0
command -v "${SYSTEMCTL_BIN}" >/dev/null && [ -d "${SYSTEMD_RUN}" ] && HAS_SYSTEMD=1

CONF_DIR="${HARDEN_CONF_DIR:-}"
[ -n "${CONF_DIR}" ] || CONF_DIR="$("${POSTCONF_BIN}" -h config_directory 2>/dev/null || echo /etc/postfix)"
MYHOSTNAME="$("${POSTCONF_BIN}" -h myhostname 2>/dev/null || hostname)"
DBTYPE="$("${POSTCONF_BIN}" -h default_database_type 2>/dev/null)"; DBTYPE="${DBTYPE:-hash}"
NO_REPLY_DOMAIN="${NO_REPLY#*@}"
# smtp_generic_maps rewrites EVERY address (sender AND recipient, envelope AND
# header). Mapping @<mail domain> would rewrite all real mail to no-reply.
[ "${MYHOSTNAME}" != "${NO_REPLY_DOMAIN}" ] \
  || die "myhostname (${MYHOSTNAME}) is the mail domain itself — refusing to map @${MYHOSTNAME} (would rewrite all mail)"
[ -n "$("${POSTCONF_BIN}" -h relayhost 2>/dev/null)" ] \
  && warn "relayhost is set — smtp_tls_policy_maps keys must then name the relayhost, not recipient domains"
log "config dir: ${CONF_DIR}; hostname: ${MYHOSTNAME}; map type: ${DBTYPE}; systemd: ${HAS_SYSTEMD}"

# --- 1. Docker bridge gateways: in RELAY_DOCKER_SUBNETS AND on this host. -----
#        (warnings go to stderr so the capture cannot swallow them)
ALL_GW="$("${DOCKER_BIN}" network ls -q --filter driver=bridge 2>/dev/null | while read -r nid; do
  out="$("${DOCKER_BIN}" network inspect "$nid" --format '{{range .IPAM.Config}}{{.Gateway}} {{end}}' 2>&1)" \
    || { warn "docker network inspect failed for ${nid}: ${out}"; continue; }
  printf '%s ' "${out}"
done | tr ' ' '\n' | sort -u)"
HOST_ADDRS="$("${IP_BIN}" -4 -o addr show 2>/dev/null | awk '{print $4}' | sed 's|/.*||')"
GATEWAYS=""
for gw in ${ALL_GW}; do
  is_ipv4 "$gw" || continue                      # IPv6 gateways: not handled here
  hit=""
  for s in ${SUBNETS}; do in_cidr "$gw" "$s" && hit=1 && break; done
  if [ -z "$hit" ]; then
    warn "gateway ${gw} is outside RELAY_DOCKER_SUBNETS — not listening there (add its subnet if those containers send mail)"
  elif ! printf '%s\n' "${HOST_ADDRS}" | grep -qxF "$gw"; then
    warn "gateway ${gw} is not an address on this host — skipped (binding it would stop postfix entirely)"
  else
    GATEWAYS="${GATEWAYS}${gw} "
  fi
done
GATEWAYS="${GATEWAYS% }"
[ -n "${GATEWAYS}" ] || die "no docker bridge gateway inside '${SUBNETS}' on this host (docker down?) — no change made"
log "docker bridge gateways: ${GATEWAYS}"

# --- 2. TLS probes — read-only, BEFORE any change. ----------------------------
with_timeout() { if command -v timeout >/dev/null; then timeout 20 "$@"; else "$@"; fi; }
probe_mx() { # probe_mx <mx> -> verify|encrypt|none
  local out
  # openssl prints "Verify return code: 0 (ok)" even when the STARTTLS
  # handshake FAILED (it then exits 1) — the exit code is load-bearing.
  out="$(with_timeout "${OPENSSL_BIN}" s_client -starttls smtp -connect "$1:25" -servername "$1" \
         -verify_hostname "$1" -CAfile "${CA_FILE}" </dev/null 2>&1)" || { echo none; return; }
  if   printf '%s' "$out" | grep -q 'Verify return code: 0 (ok)'; then echo verify
  elif printf '%s' "$out" | grep -q 'Verify return code:';        then echo encrypt
  else echo none
  fi
}
POLICY_LINES=""
for dom in ${TLS_DOMAINS}; do
  mxs="$("${DIG_BIN}" +short MX "${dom}" 2>/dev/null | sort -n | awk '{print $2}' | sed 's/\.$//')"
  [ -n "${mxs}" ] || mxs="${dom}"                 # no MX: postfix falls back to the A record
  level=verify
  for mx in ${mxs}; do
    r="$(probe_mx "${mx}")"
    log "TLS probe ${dom} -> ${mx}: ${r}"
    case "$r" in
      none)    level=none; break ;;
      encrypt) level=encrypt ;;
    esac
  done
  if [ "${level}" = none ]; then
    [ "${TLS_ALLOW_MAY}" = 1 ] \
      || die "${dom}: an MX did not complete STARTTLS from here — no change made. Fix reachability, drop the domain, or set RELAY_TLS_ALLOW_MAY=1 to leave it at 'may'"
    warn "${dom}: an MX did not complete STARTTLS — left at 'may' (RELAY_TLS_ALLOW_MAY=1)"
  else
    POLICY_LINES="${POLICY_LINES}${dom} ${level}"$'\n'
  fi
done

# --- 3. Back up; from here on, ANY failure restores. --------------------------
pf_start()   { if [ "${HAS_SYSTEMD}" = 1 ]; then "${SYSTEMCTL_BIN}" start postfix; else "${POSTFIX_BIN}" start; fi; }
pf_restart() {
  if [ "${HAS_SYSTEMD}" = 1 ]; then "${SYSTEMCTL_BIN}" restart postfix
  else "${POSTFIX_BIN}" stop >/dev/null 2>&1; "${POSTFIX_BIN}" start; fi
}
[ -f "${CONF_DIR}/main.cf" ] || die "${CONF_DIR}/main.cf not found"
BAK="${CONF_DIR}/main.cf.bak.$(date -u +%Y%m%dT%H%M%SZ).$$"
cp -p "${CONF_DIR}/main.cf" "${BAK}" || die "could not back up main.cf — no change made"
log "backup: ${BAK}"
DONE=0
restore_on_failure() {
  local rc=$?
  [ "${DONE}" = 1 ] && return
  [ "${rc}" -ne 0 ] || rc=1   # leaving before DONE=1 is a failure, whatever the code
  warn "failed after main.cf was changed — restoring ${BAK} and restarting postfix on it"
  if cp -p "${BAK}" "${CONF_DIR}/main.cf" && pf_restart >/dev/null 2>&1; then
    warn "restored: postfix is running on the previous config; nothing from this run is live"
  else
    warn "RESTORE INCOMPLETE — by hand: cp ${BAK} ${CONF_DIR}/main.cf && systemctl restart postfix"
  fi
  exit "${rc}"
}
trap restore_on_failure EXIT

OLD_INET="$("${POSTCONF_BIN}" -h inet_interfaces 2>/dev/null || true)"
NEW_INET="127.0.0.1 ${GATEWAYS}"
pc() { "${POSTCONF_BIN}" -e "$1" || die "postconf -e '$1' failed"; }

pc "inet_interfaces = ${NEW_INET}"
pc "mynetworks = 127.0.0.0/8 [::1]/128 ${SUBNETS}"
pc 'smtpd_relay_restrictions = permit_mynetworks, defer_unauth_destination'
pc 'smtpd_sasl_auth_enable = no'
pc 'disable_vrfy_command = yes'
# shellcheck disable=SC2016  # $myhostname is a postfix macro, literal on purpose
pc 'smtpd_banner = $myhostname ESMTP'
log "listeners + relay locked (loopback + bridges; mynetworks only; SASL/VRFY off)"

# --- 4. Outbound TLS: global may + per-domain mandatory TLS. ------------------
pc 'smtp_tls_security_level = may'
[ -r "${CA_FILE}" ] && pc "smtp_tls_CAfile = ${CA_FILE}"
POLICY="${CONF_DIR}/tls_policy"
{ echo "# managed by harden-postfix.sh — rewritten on every run; edit RELAY_TLS_DOMAINS instead"
  printf '%s' "${POLICY_LINES}"; } > "${POLICY}" || die "cannot write ${POLICY}"
"${POSTMAP_BIN}" "${DBTYPE}:${POLICY}" || die "postmap failed on ${POLICY} (map type ${DBTYPE})"
pc "smtp_tls_policy_maps = ${DBTYPE}:${POLICY}"
log "TLS: global may; mandatory: $(printf '%s' "${POLICY_LINES}" | tr '\n' ';' | sed 's/;$//')"

# --- 5. Delivery-problem notices. ---------------------------------------------
# bounce_notice_recipient alone is not enough: policy/resource/software
# notices go to error_notice_recipient (default: local postmaster = unread).
pc 'notify_classes = bounce, 2bounce, policy, resource, software'
pc "bounce_notice_recipient = ${OPERATOR}"
pc "2bounce_notice_recipient = ${OPERATOR}"
pc "error_notice_recipient = ${OPERATOR}"
log "delivery-problem notices -> ${OPERATOR}"

# --- 6. Never send a hostname-derived MAIL FROM. ------------------------------
GEN="${CONF_DIR}/generic"
cat > "${GEN}" <<EOF || die "cannot write ${GEN}"
# managed by harden-postfix.sh — host-local mail (cron, postmaster, bounce
# notices) would otherwise leave as <user>@${MYHOSTNAME}; providers reject
# hostname senders (501). NOTE: applies to recipients too.
@${MYHOSTNAME} ${NO_REPLY}
EOF
"${POSTMAP_BIN}" "${DBTYPE}:${GEN}" || die "postmap failed on ${GEN} (map type ${DBTYPE})"
pc "smtp_generic_maps = ${DBTYPE}:${GEN}"
log "smtp_generic_maps: @${MYHOSTNAME} -> ${NO_REPLY}"

# --- 7. Firewall + boot ordering. ---------------------------------------------
if command -v "${UFW_BIN}" >/dev/null; then
  if "${UFW_BIN}" status 2>/dev/null | grep -q '^Status: active'; then
    for s in ${SUBNETS}; do
      "${UFW_BIN}" allow from "$s" to any port 25 proto tcp >/dev/null || die "ufw allow for $s failed"
      log "ufw: allow ${s} -> :25"
    done
  else
    log "ufw inactive — no rule needed"
  fi
else
  log "ufw not installed — make sure no other firewall drops container->host:25 (symptom: client TIMEOUT)"
fi
if [ "${HAS_SYSTEMD}" = 1 ]; then
  # Debian runs the daemon as postfix@-.service; RHEL as postfix.service.
  for unit in postfix.service postfix@-.service; do
    mkdir -p "${SYSTEMD_ETC}/${unit}.d" || die "cannot create ${SYSTEMD_ETC}/${unit}.d"
    printf '[Unit]\n# harden-postfix.sh: bridge addresses must exist before postfix binds them\nAfter=docker.service\n' \
      > "${SYSTEMD_ETC}/${unit}.d/10-after-docker.conf" || die "cannot write systemd drop-in for ${unit}"
  done
  "${SYSTEMCTL_BIN}" daemon-reload || die "systemctl daemon-reload failed"
  log "systemd: postfix ordered After=docker.service"
fi

# --- 8. Validate, apply, verify. ----------------------------------------------
"${POSTFIX_BIN}" check || die "postfix check failed"

if ! "${POSTFIX_BIN}" status >/dev/null 2>&1; then
  pf_start || die "postfix start failed"
  log "postfix was not running — started"
elif [ "${OLD_INET}" != "${NEW_INET}" ]; then
  # reload does NOT rebind inet_interfaces: listeners would keep old addresses.
  pf_restart || die "postfix restart failed"
  log "inet_interfaces changed ('${OLD_INET}' -> '${NEW_INET}') — postfix RESTARTED"
else
  "${POSTFIX_BIN}" reload || die "postfix reload failed"
  log "postfix reloaded"
fi

n=0
while :; do
  L25="$("${SS_BIN}" -tln 2>/dev/null | awk '{print $4}' | grep ':25$')"
  MISSING=""
  for gw in ${GATEWAYS}; do
    printf '%s\n' "${L25}" | grep -qxF "${gw}:25" || MISSING="${MISSING} ${gw}"
  done
  n=$((n + 1))
  { [ -z "${MISSING}" ] || [ "${n}" -ge "${LISTEN_RETRIES}" ]; } && break
  sleep 1
done
UNEXPECTED=""
while read -r l; do               # read, not `for`: a "*:25" row must not glob
  [ -n "$l" ] || continue
  a="${l%:25}"
  case " 127.0.0.1 [::1] ::1 ${GATEWAYS} " in
    *" ${a} "*) ;;
    *) UNEXPECTED="${UNEXPECTED} ${l}" ;;
  esac
done <<< "${L25}"

echo
echo "== effective settings =="
"${POSTCONF_BIN}" -n inet_interfaces mynetworks smtpd_relay_restrictions \
  smtpd_sasl_auth_enable disable_vrfy_command smtp_tls_security_level \
  smtp_tls_CAfile smtp_tls_policy_maps smtp_generic_maps notify_classes \
  bounce_notice_recipient error_notice_recipient
echo "== :25 listeners =="
printf '%s\n' "${L25:-(none)}"

[ -z "${UNEXPECTED}" ] || die "postfix listens on :25 outside loopback + bridges:${UNEXPECTED} — port 25 may be public (check master.cf for a hardcoded address)"
[ -z "${MISSING}" ]    || die "not listening on bridge gateway(s):${MISSING} after ${LISTEN_RETRIES} check(s) — see 'journalctl -u postfix@-' / mail.log for the bind error"

DONE=1
echo
log "OK. Next, from a container (substitute your gateway):"
echo "  docker exec <worker> ruby -rsocket -e 'TCPSocket.new(%q{${GATEWAYS%% *}}, 25).close; puts :OK'"
