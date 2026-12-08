#!/usr/bin/env python3
"""Shared security-list logic for the nginx threat pipeline family.

Single source of truth for three things the fleet previously re-implemented
in every script (with silent drift):

1.  allow-ips-manual.conf parsing — the ONE parser, mirroring the
    reference implementation in fix-blocked-ips.py (`_parse_allow_entry`:
    split on ';' so trailing ``# comment`` text is dropped, strip the
    ``allow `` prefix and whitespace). This module additionally VALIDATES
    the token with ipaddress and returns None for junk; the reference
    returns the raw token. Parity is pinned by
    tests/test_fleet_security_lib.py::test_allow_parser_parity_with_reference.
2.  fail2ban ban-event collection — counts ONLY real ban lines
    (``NOTICE  [<jail>] Ban <ip>``), never ``Unban`` / ``Restore Ban`` /
    ``Found`` noise, and records the jail name + ban date so callers can
    apply the distinct-day rule and the botsearch-forever rule. Private /
    reserved IPs are filtered by the AGGREGATOR (aggregate_bans), not the
    line parser, so the raw event stream stays complete.
3.  Legitimate-user exemption — an IP with a successful sshd login in
    auth.log, or with authenticated-looking traffic in the app nginx access
    logs, is never permanently blocked.

CLI (used by the bash scripts so they stop re-parsing in shell):
    fleet_security_lib.py allow-entries [--allow-file PATH]
        -> bare IP/CIDR entries, one per line
    fleet_security_lib.py ban-candidates [--log PATH ...] [--allow-file PATH]
        [--auth-log PATH] [--access-log PATH ...]
        [--min-distinct-days N] [--botsearch-jail NAME ...]
        -> IPs that qualify for a PERMANENT block, one per line
    fleet_security_lib.py ignoreip-content [--allow-file PATH]
        -> fail2ban jail.d drop-in content with ignoreip = 127.0.0.1/8 ::1
           + every allow entry (for jail.d/00-allowlist.local)

Jail-name policy (2026-12-08 incident): a ban by a *botsearch* jail is a
confirmed scanner (probes of /wp-admin, .env, package.json), so one such ban
qualifies. Any other jail (http-auth, limit-req, sshd) is a rate-limit trip
that a legitimate user can trigger once, so a permanent block requires
``--min-distinct-days`` (default 3) distinct-day bans within the retained
fail2ban logs. Nothing else auto-blocks.

All read paths are overridable for hermetic tests; a file that cannot be
read is treated as absent (logs) or empty (allowlist) — the allowlist is
root-owned on hosts, and the pipeline must not fail on a host where the
operator has not installed it.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sys
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Set, Tuple

# ── Allowlist parsing (reference: fix-blocked-ips.py `_parse_allow_entry`) ──
# The SAME rules every consumer must follow:
#   - a line must start with `allow `
#   - split on the first ';' so trailing `# comment` text is dropped
#   - strip whitespace around the resulting IP/CIDR token
#   - `# comment` lines and blank lines are skipped
_ALLOW_PREFIX_RE = re.compile(r"^allow\s+")


def parse_allow_entry(line: str) -> Optional[str]:
    """Parse one line of allow-ips-manual.conf into a bare IP/CIDR.

    Returns None for comments, blanks, and anything not shaped like an
    ``allow`` directive. Mirrors fix-blocked-ips.py `_parse_allow_entry`
    exactly (that file is the reference implementation).
    """
    line = line.strip()
    if not line.startswith("allow "):
        return None
    ip_part = line.split(";", 1)[0]
    ip_part = _ALLOW_PREFIX_RE.sub("", ip_part, count=1).strip()
    if not ip_part:
        return None
    try:
        if "/" in ip_part:
            ipaddress.ip_network(ip_part, strict=False)
        else:
            ipaddress.ip_address(ip_part)
    except ValueError:
        return None
    return ip_part


def read_allow_entries(allow_file: Optional[str] = None) -> List[str]:
    """Return validated bare IP/CIDR entries from allow-ips-manual.conf.

    An unreadable file yields [] — on hosts where the operator has not
    installed the file (or the agent has no read permission), an empty
    allowlist is the safe side for a *blocker* (nothing is exempted).
    """
    path = allow_file or os.environ.get("ALLOW_MANUAL", "/etc/nginx/allow-ips-manual.conf")
    entries: List[str] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                entry = parse_allow_entry(line)
                if entry is not None:
                    entries.append(entry)
    except OSError:
        return []
    return entries


def is_allowed(ip: str, allow_file: Optional[str] = None,
               allow_entries: Optional[Sequence[str]] = None) -> bool:
    """True when `ip` is exactly allow-listed or inside an allowed CIDR."""
    if allow_entries is None:
        allow_entries = read_allow_entries(allow_file)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allow_entries:
        if "/" in entry:
            try:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        elif entry == ip:
            return True
    return False


# ── fail2ban ban-event parsing ──────────────────────────────────────────────
# Real fail2ban ban lines look like:
#   2026-12-04 05:00:01,123 fail2ban.actions [12345]: NOTICE  [hermes-limit-req] Ban 1.2.3.4
# The old `grep -i "Ban"` also matched "Unban" and "Restore Ban" lines — that
# is the 2026-12-08 false-positive class. Only NOTICE <jail> Ban <ip> counts.
_BAN_LINE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})\s+\d{2}:\d{2}:\d{2}[,\d]*\s+"
    r"\S+\s+\[\d+\]:\s+NOTICE\s+"
    r"\[(?P<jail>[^\]]+)\]\s+Ban\s+(?P<ip>\d{1,3}(?:\.\d{1,3}){3})"
)


@dataclass(frozen=True)
class BanEvent:
    ip: str
    jail: str
    date: str  # YYYY-MM-DD


def parse_ban_line(line: str) -> Optional[BanEvent]:
    """Parse one fail2ban log line into a BanEvent, or None if not a real ban.

    NOTE: this parser validates only the IP octet range. Private/reserved
    IP filtering is deliberately deferred to aggregate_bans, so the raw
    event stream stays complete for callers that need it.
    """
    m = _BAN_LINE_RE.search(line)
    if not m:
        return None
    ip = m.group("ip")
    parts = [int(p) for p in ip.split(".")]
    if not all(0 <= p <= 255 for p in parts):
        return None
    jail = m.group("jail")
    return BanEvent(ip=ip, jail=jail, date=m.group("date"))


def iter_ban_events(log_paths: Sequence[str]) -> Iterable[BanEvent]:
    """Yield BanEvents from plain + gzip log files. Unreadable files are skipped.

    A host whose fail2ban.log is root-only (the common case) simply yields
    nothing; the pipeline reports that separately via its own checks.
    """
    import gzip

    for path in log_paths:
        if not path:
            continue
        try:
            if path.endswith(".gz"):
                fh = gzip.open(path, "rt", encoding="utf-8", errors="replace")
            else:
                fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                ev = parse_ban_line(line)
                if ev is not None:
                    yield ev


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_private or addr.is_loopback or addr.is_link_local \
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return False
    return True


def aggregate_bans(
    log_paths: Sequence[str],
    min_distinct_days: int = 3,
    botsearch_jails: Sequence[str] = ("hermes-botsearch",),
) -> List[BanEvent]:
    """Return the ban events that qualify an IP for a PERMANENT block.

    Rule (2026-12-08 incident fix):
      - any ban by a botsearch jail  -> qualifies (confirmed scanner)
      - otherwise: at least `min_distinct_days` distinct-day bans within the
        retained logs -> qualifies (repeat offender)
      - private/reserved IPs never qualify
    The caller decides what to do with the qualifying events (block list,
    log line, exemption cross-check).
    """
    by_ip: dict = {}
    for ev in iter_ban_events(log_paths):
        if not _is_public_ip(ev.ip):
            continue
        by_ip.setdefault(ev.ip, []).append(ev)
    qualifying: List[BanEvent] = []
    for ip, events in by_ip.items():
        distinct_days = {ev.date for ev in events}
        is_botsearch = any(ev.jail in botsearch_jails for ev in events)
        if is_botsearch or len(distinct_days) >= min_distinct_days:
            qualifying.extend(events)
    return qualifying


# ── Legitimate-user exemption ───────────────────────────────────────────────
# An IP is exempt from a permanent block when it shows clear signs of being a
# real user:
#   - "Accepted publickey|password" in sshd auth.log lines, or
#   - authenticated-looking app traffic in nginx access logs (a 303 on a POST
#     to a sign-in endpoint, or generally 2xx/3xx traffic on app paths).
_ACCEPTED_SSH_RE = re.compile(
    r"Accepted\s+(?:publickey|password)\s+for\s+\S+\s+from\s+(\d{1,3}(?:\.\d{1,3}){3})"
)
# nginx combined-format access log:
#   <ip> - - [08/Dec/2026:10:25:25 +0900] "POST /en/users/sign_in HTTP/1.1" 303 0 "-" "..."
_NGINX_LINE_RE = re.compile(
    r'^(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+\S+\s+\S+\s+\[[^\]]+\]\s+'
    r'"(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+HTTP[^"]*"\s+'
    r'(?P<status>\d{3})'
)
_SIGN_IN_PATH_RE = re.compile(r"/users/sign_in|/signin|/login|/sessions", re.IGNORECASE)
_APP_PATH_RE = re.compile(r"^/(?:en/|ko/|ja/)?(?:users|societies|songs|members|sessions|admin)", re.IGNORECASE)


def _ssh_success_ips(auth_log: Optional[str]) -> Set[str]:
    ips: Set[str] = set()
    path = auth_log or "/var/log/auth.log"
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _ACCEPTED_SSH_RE.search(line)
                if m:
                    ips.add(m.group(1))
    except OSError:
        return set()
    return ips


def _nginx_auth_traffic_ips(access_logs: Sequence[str]) -> Set[str]:
    """IPs whose access-log traffic looks like a signed-in user.

    Strong signal: a POST to a sign-in endpoint answered 303 (the standard
    Rails "you authenticated, now go" response). Weaker but still clear:
    2xx/3xx responses on app content paths. Either counts.
    """
    strong: Set[str] = set()
    weak: Set[str] = set()
    for path in access_logs:
        if not path:
            continue
        try:
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                m = _NGINX_LINE_RE.search(line)
                if not m:
                    continue
                ip = m.group("ip")
                method, req_path, status = m.group("method"), m.group("path"), int(m.group("status"))
                if not _is_public_ip(ip):
                    continue
                if status < 200 or status >= 400:
                    continue
                if method == "POST" and _SIGN_IN_PATH_RE.search(req_path) and status == 303:
                    strong.add(ip)
                elif _APP_PATH_RE.search(req_path):
                    weak.add(ip)
    return strong | weak


def exemption_reasons(
    ip: str,
    auth_log: Optional[str] = None,
    access_logs: Optional[Sequence[str]] = None,
    allow_file: Optional[str] = None,
    allow_entries: Optional[Sequence[str]] = None,
) -> List[str]:
    """Return the reasons `ip` must never be permanently blocked ([] = not exempt).

    Reasons checked (2026-12-08 incident):
      - allowlisted (exact or inside an allowed CIDR)
      - successful sshd login in auth.log
      - authenticated-looking traffic in the app nginx access logs
    """
    reasons: List[str] = []
    if is_allowed(ip, allow_file=allow_file, allow_entries=allow_entries):
        reasons.append("allowlisted")
    if ip in _ssh_success_ips(auth_log):
        reasons.append("successful SSH login in auth.log")
    if ip in _nginx_auth_traffic_ips(list(access_logs) if access_logs else []):
        reasons.append("authenticated traffic in nginx access logs")
    return reasons


def ban_candidates(
    log_paths: Sequence[str],
    min_distinct_days: int = 3,
    botsearch_jails: Sequence[str] = ("hermes-botsearch",),
    auth_log: Optional[str] = None,
    access_logs: Optional[Sequence[str]] = None,
    allow_file: Optional[str] = None,
) -> List[Tuple[str, List[str]]]:
    """Return [(ip, [qualifying reasons])] for IPs that deserve a permanent block.

    Exemptions are applied last: an IP that qualifies by bans but is
    allowlisted / has SSH logins / has authenticated traffic is dropped.
    """
    events = aggregate_bans(
        log_paths, min_distinct_days=min_distinct_days,
        botsearch_jails=list(botsearch_jails),
    )
    allow_entries = read_allow_entries(allow_file)
    out: List[Tuple[str, List[str]]] = []
    for ip in sorted({ev.ip for ev in events}):
        reasons = exemption_reasons(
            ip, auth_log=auth_log, access_logs=access_logs,
            allow_file=allow_file, allow_entries=allow_entries,
        )
        if reasons:
            continue
        jail_reasons = sorted({f"{ev.jail}@{ev.date}" for ev in events if ev.ip == ip})
        out.append((ip, jail_reasons))
    return out


# ── fail2ban ignoreip drop-in ───────────────────────────────────────────────
def ignoreip_content(allow_entries: Sequence[str]) -> str:
    """Build a jail.d drop-in that whitelists the manual allowlist in fail2ban.

    ``ignoreip = 127.0.0.1/8 ::1 <allow entries...>`` under [DEFAULT] so every
    jail inherits it. Returns the full file content ready for
    /etc/fail2ban/jail.d/00-allowlist.local.
    """
    base = ["127.0.0.1/8", "::1"]
    for entry in allow_entries:
        if entry not in base and entry not in ("127.0.0.1", "::1"):
            base.append(entry)
    return (
        "# Generated from /etc/nginx/allow-ips-manual.conf by "
        "fleet_security_lib.py (sync-allow-ips-to-fail2ban.sh).\n"
        "# Keeps fail2ban ignoreip in sync with the nginx manual allowlist so\n"
        "# a legitimately allow-listed operator/office IP can never be banned\n"
        "# and then permanently blocked by the threat pipeline.\n"
        "[DEFAULT]\n"
        f"ignoreip = {' '.join(base)}\n"
    )


# ── CLI ─────────────────────────────────────────────────────────────────────
def _iter_log_files(files: Sequence[str]) -> List[str]:
    """Expand `--log` values: a directory contributes its fail2ban.log* files."""
    out: List[str] = []
    for f in files:
        if os.path.isdir(f):
            for name in sorted(os.listdir(f)):
                full = os.path.join(f, name)
                if name.startswith("fail2ban.log") and os.path.isfile(full):
                    out.append(full)
        elif f:
            out.append(f)
    return out


def _cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_allow = sub.add_parser("allow-entries", help="list allow-ips-manual.conf entries")
    p_allow.add_argument("--allow-file")

    p_bans = sub.add_parser("ban-candidates", help="IPs qualifying for a permanent block")
    p_bans.add_argument("--log", action="append", default=[])
    p_bans.add_argument("--allow-file")
    p_bans.add_argument("--auth-log")
    p_bans.add_argument("--access-log", action="append", default=[])
    p_bans.add_argument("--min-distinct-days", type=int, default=3)
    p_bans.add_argument("--botsearch-jail", action="append", default=[])

    p_ig = sub.add_parser("ignoreip-content", help="fail2ban jail.d drop-in content")
    p_ig.add_argument("--allow-file")

    args = parser.parse_args()

    if args.cmd == "allow-entries":
        for e in read_allow_entries(args.allow_file):
            print(e)
        return 0

    if args.cmd == "ignoreip-content":
        sys.stdout.write(ignoreip_content(read_allow_entries(args.allow_file)))
        return 0

    if args.cmd == "ban-candidates":
        logs = _iter_log_files(args.log)
        bots = args.botsearch_jail or ["hermes-botsearch"]
        candidates = ban_candidates(
            logs,
            min_distinct_days=args.min_distinct_days,
            botsearch_jails=bots,
            auth_log=args.auth_log,
            access_logs=args.access_log,
            allow_file=args.allow_file,
        )
        for ip, _reasons in candidates:
            print(ip)
        return 0

    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
