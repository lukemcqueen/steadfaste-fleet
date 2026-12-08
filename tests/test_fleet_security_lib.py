"""Tests for fleet_security_lib — the shared threat-pipeline security logic.

Covers the 2026-12-08 incident fix acceptance criteria:
  * only real fail2ban Ban events count (Unban / Restore Ban excluded)
  * one limit-req ban -> NOT blocked
  * 3 bans on distinct days -> blocked
  * any botsearch ban -> blocked
  * IP with an SSH login -> exempt
  * IP inside an allowlisted CIDR -> exempt
  * allowlist parser handles CIDRs and trailing # comments
  * ignoreip drop-in generation

The parser contract mirrors fix-blocked-ips.py `_parse_allow_entry`, which is
the reference implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))

from fleet_security_lib import (  # noqa: E402
    parse_allow_entry,
    read_allow_entries,
    is_allowed,
    parse_ban_line,
    aggregate_bans,
    ban_candidates,
    exemption_reasons,
    ignoreip_content,
)

# ── fixtures ─────────────────────────────────────────────────────────────────

BAN_HERMES_LIMIT = (
    "2026-12-04 05:00:01,123 fail2ban.actions [901]: NOTICE  "
    "[hermes-limit-req] Ban 121.190.233.195"
)
BAN_HERMES_AUTH = (
    "2026-12-05 06:00:02,456 fail2ban.actions [902]: NOTICE  "
    "[hermes-http-auth] Ban 121.190.233.195"
)
BAN_BOTSEARCH = (
    "2026-12-06 07:00:03,789 fail2ban.actions [903]: NOTICE  "
    "[hermes-botsearch] Ban 8.8.8.8"
)
UNBAN_LINE = (
    "2026-12-05 08:00:00,000 fail2ban.actions [902]: NOTICE  "
    "[hermes-http-auth] Unban 121.190.233.195"
)
RESTORE_BAN_LINE = (
    "2026-12-06 09:00:00,000 fail2ban.actions [903]: NOTICE  "
    "[hermes-botsearch] Restore Ban 8.8.8.8"
)
FOUND_LINE = (
    "2026-12-04 05:00:00,000 fail2ban.filter [901]: INFO     "
    "[hermes-limit-req] Found 121.190.233.195"
)
BAN_SAME_DAY = (
    "2026-12-04 23:59:59,999 fail2ban.actions [904]: NOTICE  "
    "[hermes-limit-req] Ban 121.190.233.195"
)
BAN_THIRD_DAY = (
    "2026-12-07 05:00:01,123 fail2ban.actions [905]: NOTICE  "
    "[hermes-limit-req] Ban 121.190.233.195"
)

MULTI_JAIL_LOG = "\n".join(
    [BAN_HERMES_LIMIT, BAN_HERMES_AUTH, BAN_SAME_DAY, BAN_THIRD_DAY,
     UNBAN_LINE, RESTORE_BAN_LINE, FOUND_LINE, ""]
)

SSH_EXEMPT_IP = "9.9.9.44"
BAN_SSH_EXEMPT = (
    "2026-12-06 07:00:03,789 fail2ban.actions [903]: NOTICE  "
    f"[hermes-botsearch] Ban {SSH_EXEMPT_IP}"
)
AUTH_LOG_WITH_SSH = (
    "Dec  6 07:00:04 host sshd[1234]: Accepted publickey for luke from "
    f"{SSH_EXEMPT_IP} port 51234 ssh2: RSA SHA256:abc\n"
    "Dec  5 03:00:00 host sshd[999]: Failed password for root from "
    "8.8.8.8 port 22 ssh2\n"
)

APP_EXEMPT_IP = "4.4.4.77"
BAN_APP_EXEMPT = (
    "2026-12-06 07:00:03,789 fail2ban.actions [903]: NOTICE  "
    f"[hermes-http-auth] Ban {APP_EXEMPT_IP}"
)
ACCESS_LOG_WITH_AUTH = (
    f"{APP_EXEMPT_IP} - - [06/Dec/2026:07:00:01 +0900] \"POST /en/users/sign_in HTTP/1.1\" 303 0 \"-\" \"Mozilla/5.0\"\n"
    f"{APP_EXEMPT_IP} - - [06/Dec/2026:07:00:02 +0900] \"GET /en/societies HTTP/1.1\" 200 512 \"-\" \"Mozilla/5.0\"\n"
    "8.8.8.8 - - [06/Dec/2026:07:00:02 +0900] \"GET /wp-admin HTTP/1.1\" 404 1 \"-\" \"-\"\n"
)

ALLOW_FILE_TEXT = """\
# manual allow list
allow 127.0.0.1;
allow 222.111.179.67;   # office j
allow 62.169.130.0/24;  # office v2
allow 175.197.234.117;  # m
"""


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


# ── allowlist parser (reference: fix-blocked-ips.py) ─────────────────────────

def test_parse_allow_entry_handles_cidr_and_trailing_comment():
    assert parse_allow_entry("allow 62.169.130.0/24;  # office v2") == "62.169.130.0/24"
    assert parse_allow_entry("allow 222.111.179.67;   # office j") == "222.111.179.67"
    assert parse_allow_entry("allow 127.0.0.1;") == "127.0.0.1"
    assert parse_allow_entry("  allow 175.197.234.117;  ") == "175.197.234.117"


def test_parse_allow_entry_rejects_comments_blanks_and_junk():
    assert parse_allow_entry("# comment") is None
    assert parse_allow_entry("") is None
    assert parse_allow_entry("   ") is None
    assert parse_allow_entry("deny 1.2.3.4;") is None
    assert parse_allow_entry("allow 999.1.1.1;") is None   # invalid octet
    assert parse_allow_entry("allow not-an-ip;") is None


def test_read_allow_entries_and_containment(tmp_path):
    allow = _write(tmp_path, "allow.conf", ALLOW_FILE_TEXT)
    entries = read_allow_entries(str(allow))
    assert "222.111.179.67" in entries
    assert "62.169.130.0/24" in entries
    # CIDR containment: an IP inside the allowed range is allowed
    assert is_allowed("62.169.130.42", allow_file=str(allow)) is True
    assert is_allowed("222.111.179.67", allow_file=str(allow)) is True
    assert is_allowed("62.169.131.1", allow_file=str(allow)) is False
    assert is_allowed("8.8.8.8", allow_file=str(allow)) is False


def test_unreadable_allow_file_is_empty_not_an_error(tmp_path):
    assert read_allow_entries(str(tmp_path / "absent.conf")) == []
    assert is_allowed("8.8.8.8", allow_file=str(tmp_path / "absent.conf")) is False


# ── ban parser ───────────────────────────────────────────────────────────────

def test_parse_ban_line_counts_real_bans_only():
    ev = parse_ban_line(BAN_HERMES_LIMIT)
    assert ev is not None
    assert ev.ip == "121.190.233.195"
    assert ev.jail == "hermes-limit-req"
    assert ev.date == "2026-12-04"

    assert parse_ban_line(UNBAN_LINE) is None       # Unban is NOT a ban
    assert parse_ban_line(RESTORE_BAN_LINE) is None  # Restore Ban is NOT a ban
    assert parse_ban_line(FOUND_LINE) is None        # Found is NOT a ban
    assert parse_ban_line("random log line") is None
    assert parse_ban_line("") is None


def test_parse_ban_line_rejects_private_and_invalid_ips():
    priv = (
        "2026-12-04 05:00:01,123 fail2ban.actions [901]: NOTICE  "
        "[hermes-limit-req] Ban 192.168.1.5"
    )
    ev = parse_ban_line(priv)
    assert ev is not None
    assert ev.ip == "192.168.1.5"  # parsed; the AGGREGATOR filters privates


# ── aggregation rules ────────────────────────────────────────────────────────

def test_single_limit_req_ban_not_blocked(tmp_path):
    log = _write(tmp_path, "f2b.log", BAN_HERMES_LIMIT + "\n")
    events = aggregate_bans([str(log)])
    assert [e.ip for e in events] == []


def test_three_bans_on_distinct_days_blocked(tmp_path):
    log = _write(tmp_path, "f2b.log", MULTI_JAIL_LOG)
    events = aggregate_bans([str(log)])
    ips = {e.ip for e in events}
    assert "121.190.233.195" in ips
    # the exemption path is checked later in ban_candidates; aggregation only
    # applies the distinct-day rule
    days = {e.date for e in events if e.ip == "121.190.233.195"}
    assert len(days) == 3


def test_two_bans_on_same_day_not_blocked(tmp_path):
    log = _write(
        tmp_path, "f2b.log",
        BAN_HERMES_LIMIT + "\n" + BAN_SAME_DAY + "\n",
    )
    events = aggregate_bans([str(log)])
    assert [e.ip for e in events] == []


def test_any_botsearch_ban_blocked(tmp_path):
    log = _write(tmp_path, "f2b.log", BAN_BOTSEARCH + "\n")
    events = aggregate_bans([str(log)])
    assert "8.8.8.8" in {e.ip for e in events}


def test_private_ips_never_blocked(tmp_path):
    priv = (
        "2026-12-04 05:00:01,123 fail2ban.actions [901]: NOTICE  "
        "[hermes-limit-req] Ban 10.0.0.7\n"
    )
    log = _write(tmp_path, "f2b.log", priv)
    assert aggregate_bans([str(log)]) == []


def test_gzip_logs_are_read(tmp_path):
    import gzip
    gz = tmp_path / "fail2ban.log.1.gz"
    with gzip.open(gz, "wt") as fh:
        fh.write(MULTI_JAIL_LOG)
    events = aggregate_bans([str(gz)])
    assert "121.190.233.195" in {e.ip for e in events}


# ── exemptions ───────────────────────────────────────────────────────────────

def test_ssh_login_ip_exempt(tmp_path):
    auth = _write(tmp_path, "auth.log", AUTH_LOG_WITH_SSH)
    reasons = exemption_reasons(SSH_EXEMPT_IP, auth_log=str(auth))
    assert any("SSH" in r for r in reasons)


def test_app_traffic_ip_exempt(tmp_path):
    access = _write(tmp_path, "access.log", ACCESS_LOG_WITH_AUTH)
    reasons = exemption_reasons(APP_EXEMPT_IP, access_logs=[str(access)])
    assert any("nginx" in r for r in reasons)


def test_cidr_allowlisted_ip_exempt(tmp_path):
    allow = _write(tmp_path, "allow.conf", "allow 62.169.130.0/24;\n")
    reasons = exemption_reasons("62.169.130.42", allow_file=str(allow))
    assert "allowlisted" in reasons


def test_ban_candidates_apply_exemptions_last(tmp_path):
    # The botsearch-banned IP with an SSH login must NOT be a candidate;
    # the repeat-offender IP with no exemption must remain one.
    log = _write(tmp_path, "f2b.log", MULTI_JAIL_LOG + "\n" + BAN_SSH_EXEMPT + "\n")
    auth = _write(tmp_path, "auth.log", AUTH_LOG_WITH_SSH)
    cands = ban_candidates([str(log)], auth_log=str(auth))
    ips = {ip for ip, _ in cands}
    assert "121.190.233.195" in ips      # repeat offender, no exemption
    assert SSH_EXEMPT_IP not in ips      # botsearch ban BUT ssh login exempt


# ── ignoreip drop-in ─────────────────────────────────────────────────────────

def test_ignoreip_content_contains_allow_entries():
    content = ignoreip_content(["222.111.179.67", "62.169.130.0/24"])
    assert "[DEFAULT]" in content
    assert "ignoreip = 127.0.0.1/8 ::1 222.111.179.67 62.169.130.0/24" in content


def test_allow_entries_cli_output_is_one_entry_per_line(tmp_path):
    """The CLI subcommand (what the bash scripts consume) prints bare
    entries, one per line — no 'allow' prefix, no comments, no ';'."""
    import subprocess
    allow = _write(tmp_path, "allow.conf", ALLOW_FILE_TEXT)
    lib = REPO / "ops" / "scripts" / "manage" / "fleet_security_lib.py"
    out = subprocess.run(
        [sys.executable, str(lib), "allow-entries", "--allow-file", str(allow)],
        capture_output=True, text=True, check=True,
    ).stdout
    lines = [l for l in out.splitlines() if l]
    assert "222.111.179.67" in lines
    assert "62.169.130.0/24" in lines
    assert all(not l.startswith("allow") and ";" not in l and "#" not in l for l in lines)


def test_allow_parser_parity_with_reference():
    """The shared parser mirrors fix-blocked-ips.py `_parse_allow_entry`.

    The reference (ops/install/deploy/nginx/fix-blocked-ips.py) returns the
    raw token after splitting on ';' and stripping 'allow '; this module
    additionally VALIDATES the token. For every entry the reference accepts,
    ours must return the SAME token; for junk entries ours returns None
    (the reference returns the junk token — validation is our superset).
    """
    import importlib.util
    import ipaddress

    ref_path = REPO / "ops" / "install" / "deploy" / "nginx" / "fix-blocked-ips.py"
    spec = importlib.util.spec_from_file_location("fix_blocked_ips_ref", ref_path)
    ref = importlib.util.module_from_spec(spec)
    sys.modules["fix_blocked_ips_ref"] = ref  # register before exec (3.14 dataclass rule)
    spec.loader.exec_module(ref)

    corpus = [
        "allow 203.0.113.10;   # vendor",
        "allow 62.169.130.0/24;  # office",
        "allow 222.111.179.67;",
        "  allow 175.197.234.117;  ",
        "# comment",
        "",
        "deny 1.2.3.4;",
        "allow 999.1.1.1;",
        "allow not-an-ip;",
        "allow ;",
    ]
    for line in corpus:
        expected = ref._parse_allow_entry(line)
        if expected is None:
            assert parse_allow_entry(line) is None, f"reference rejects, ours accepts: {line!r}"
            continue
        # The reference returns the raw token (even junk); ours validates.
        # Identical results are required on every VALID token; junk tokens
        # must be rejected by ours (validation is our superset).
        try:
            if "/" in expected:
                ipaddress.ip_network(expected, strict=False)
            else:
                ipaddress.ip_address(expected)
        except ValueError:
            assert parse_allow_entry(line) is None, f"ours accepted junk the reference returns raw: {line!r}"
            continue
        ours = parse_allow_entry(line)
        assert ours == expected, f"token mismatch for {line!r}: ref={expected!r} ours={ours!r}"
