"""Tests for the fleet-doctor blocked-IP false-positive check.

(2026-12-08 incident) The operator's own IP was permanently blocked because a
single fail2ban ban was auto-added to blocked_ips.add and deployed as a deny
rule. This check must FAIL when /etc/nginx/blocked_ips.conf still contains an
IP that is allow-listed in allow-ips-manual.conf OR has a successful SSH
login in auth.log — so a re-block is caught at the doctor, not on the live
site.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))

from fleet_doctor.checks import (  # noqa: E402
    blocked_ip_false_positive_verdict,
    is_in_entries,
    check_blocked_ip_false_positives,
)
from fleet_doctor.results import Results  # noqa: E402

BLOCKED_CONF_CLEAN = "deny 203.0.113.99;\ndeny 203.0.113.98;\n"
BLOCKED_CONF_WITH_ALLOWED = "deny 222.111.179.67;\ndeny 203.0.113.99;\n"
ALLOW_FILE = "allow 222.111.179.67;   # office j\nallow 62.169.130.0/24;  # v2\n"
AUTH_LOG = (
    "Dec  6 07:00:04 host sshd[1234]: Accepted publickey for luke from "
    "198.51.100.7 port 51234 ssh2: RSA SHA256:abc\n"
)
BLOCKED_CONF_WITH_SSH = "deny 198.51.100.7;\n"  # the IP that has a successful SSH login


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_is_in_entries_exact_and_cidr():
    entries = ["222.111.179.67", "62.169.130.0/24"]
    assert is_in_entries("222.111.179.67", entries) is True
    assert is_in_entries("62.169.130.42", entries) is True
    assert is_in_entries("62.169.131.1", entries) is False
    assert is_in_entries("8.8.8.8", entries) is False


def test_clean_blocked_conf_passes(tmp_path):
    status, detail, _ = blocked_ip_false_positive_verdict(
        _write(tmp_path, "blocked.conf", BLOCKED_CONF_CLEAN),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        _write(tmp_path, "auth.log", AUTH_LOG),
    )
    assert status == "PASS", f"expected PASS, got {status}: {detail}"


def test_allowlisted_blocked_ip_fails(tmp_path):
    status, detail, _ = blocked_ip_false_positive_verdict(
        _write(tmp_path, "blocked.conf", BLOCKED_CONF_WITH_ALLOWED),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        _write(tmp_path, "auth.log", AUTH_LOG),
    )
    assert status == "FAIL", f"expected FAIL, got {status}: {detail}"
    assert "222.111.179.67" in detail
    assert "allow-listed" in detail


def test_ssh_login_blocked_ip_fails(tmp_path):
    status, detail, _ = blocked_ip_false_positive_verdict(
        _write(tmp_path, "blocked.conf", BLOCKED_CONF_WITH_SSH),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        _write(tmp_path, "auth.log", AUTH_LOG),
    )
    assert status == "FAIL", f"expected FAIL, got {status}: {detail}"
    assert "198.51.100.7" in detail
    assert "SSH login" in detail


def test_unreadable_auth_log_warns_but_allowlisted_still_fails(tmp_path):
    # auth.log is root-only on real hosts: the SSH axis is unverifiable, but
    # an allow-listed blocked IP must still FAIL (the allowlist axis is
    # readable by the doctor).
    status, detail, _ = blocked_ip_false_positive_verdict(
        _write(tmp_path, "blocked.conf", BLOCKED_CONF_WITH_ALLOWED),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        str(tmp_path / "absent-auth.log"),
    )
    assert status == "FAIL", f"expected FAIL, got {status}: {detail}"
    assert "222.111.179.67" in detail

    status2, detail2, _ = blocked_ip_false_positive_verdict(
        _write(tmp_path, "blocked.conf", BLOCKED_CONF_CLEAN),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        str(tmp_path / "absent-auth.log"),
    )
    assert status2 == "WARN", f"expected WARN, got {status2}: {detail2}"
    assert "unreadable" in detail2


def test_missing_blocked_conf_is_info(tmp_path):
    status, detail, _ = blocked_ip_false_positive_verdict(
        str(tmp_path / "absent.conf"),
        _write(tmp_path, "allow.conf", ALLOW_FILE),
        _write(tmp_path, "auth.log", AUTH_LOG),
    )
    assert status == "INFO", f"expected INFO, got {status}: {detail}"


def test_check_registers_through_results(tmp_path):
    res = Results()
    check_blocked_ip_false_positives(
        res,
        blocked_conf=_write(tmp_path, "blocked.conf", BLOCKED_CONF_WITH_ALLOWED),
        allow_file=_write(tmp_path, "allow.conf", ALLOW_FILE),
        auth_log=_write(tmp_path, "auth.log", AUTH_LOG),
    )
    names = [c["name"] for c in res.checks]
    assert "Blocked-IP false positives" in names
    row = next(c for c in res.checks if c["name"] == "Blocked-IP false positives")
    assert row["status"] == "FAIL"


def test_shared_allowlist_loader_registers_module_before_exec(tmp_path):
    """The loader must register fleet_security_lib in sys.modules BEFORE exec.

    Python 3.14 dataclasses resolve their __module__ against sys.modules at
    class-creation time; an unregistered module raises AttributeError, which
    the loader's except would swallow into an EMPTY allowlist — silently
    turning the allowlisted-IP FAIL into a PASS. A healthy load must return
    the parsed entries, proving registration ran.
    """
    from fleet_doctor.checks import _read_allow_entries_shared
    allow = _write(tmp_path, "allow.conf", "allow 222.111.179.67;  # office\n")
    entries = _read_allow_entries_shared(allow)
    assert entries == ["222.111.179.67"], entries


def test_shared_allowlist_loader_returns_empty_on_broken_library(monkeypatch, tmp_path):
    """A broken library must degrade to [] (the except path), never raise —
    and never pretend the allowlist was read."""
    import importlib.util
    from fleet_doctor.checks import _read_allow_entries_shared

    def boom(*a, **k):
        raise RuntimeError("simulated library failure")

    monkeypatch.setattr(importlib.util, "spec_from_file_location", boom)
    entries = _read_allow_entries_shared(str(tmp_path / "allow.conf"))
    assert entries == []
