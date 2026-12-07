#!/usr/bin/env python3
"""Tests for the doctor's stale-systemd-units check being canonical-role-aware.

Parent story: fleet_doctor `expected_user_units` named units that do not
exist on any host (steadfaste-fleet-langfuse.service — langfuse runs under
Docker Compose), so the stale-units check exempted nothing real while LIVE
canonical units (fleet-gateway, fleet-gateway-<host>0001, health-vector,
hermes-gateway, ollama) that failed were falsely reported as stale — the
suggested remediation (`systemctl disable --now && rm`) targets real
services. units/1 (2026-12-03, four-host survey) produced the canonical
per-role unit table; units/2 makes the doctor drive its exempt list from
that table, role-conditional (orchestrator vs server-agent).

Run: python3 -m pytest tests/test_doctor_stale_units.py -q
"""
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO / "ops" / "scripts" / "manage") not in sys.path:
    sys.path.insert(0, str(_REPO / "ops" / "scripts" / "manage"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402


def _stale_check(res):
    for c in res.checks:
        if c["name"] == "Systemd stale units":
            return c
    return None


def _failed_lines(units, load="loaded"):
    """systemctl --user list-units --state=failed output for the given units.

    Format: [bullet] UNIT LOAD ACTIVE SUB DESCRIPTION — the bullet column is
    only present for failed/masked units.
    """
    return "".join(
        "\u25cf %s %s failed failed \n" % (u, load) for u in units
    )


def _make_run_bg(failed_lines, enabled=True):
    def fake_run_bg(cmd, timeout=10):
        s = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "list-units" in s and "--state=failed" in s:
            return failed_lines
        if "list-units" in s and "--state=activating" in s:
            return ""
        if "is-enabled" in s:
            return "enabled" if enabled else "disabled"
        if "ls /etc/systemd/system/hermes-" in s:
            return ""
        if cmd[:1] == ["df", "-h", "/"]:
            return "Filesystem Size Used Avail Use% Mounted\n/dev/x 100G 4G 96G 4% /\n"
        if "is-active" in s:
            return "inactive"
        if "loginctl" in s:
            return "Linger=yes"
        if cmd and cmd[0] == "hostname":
            return "esther"
        return ""

    return fake_run_bg


def _run(monkeypatch, role, failed_lines, enabled=True):
    monkeypatch.setattr(checks, "AGENT_ROLE", role)
    monkeypatch.setattr(checks, "IS_LINUX", True)
    monkeypatch.setattr(checks, "run_bg", _make_run_bg(failed_lines, enabled))
    res = Results()
    checks.check_system(res)
    return _stale_check(res)


def test_canonical_source_has_no_langfuse():
    """The canonical table must not carry the false langfuse exemption."""
    assert hasattr(checks, "CANONICAL_USER_UNITS"), (
        "expected_user_units must be driven from a single canonical source"
    )
    for role, units in checks.CANONICAL_USER_UNITS.items():
        assert "steadfaste-fleet-langfuse.service" not in units, (
            f"langfuse is NOT a user unit anywhere (docker compose) — role {role}"
        )


def test_canonical_table_covers_orchestrator_and_server():
    assert set(checks.CANONICAL_USER_UNITS) == {"orchestrator", "server"}
    assert "fleet-bus.service" in checks.CANONICAL_USER_UNITS["orchestrator"]
    assert "fleet-bus.service" not in checks.CANONICAL_USER_UNITS["server"]


def test_orchestrator_canonical_units_not_stale(monkeypatch):
    """Every canonical orchestrator unit in failed state is a real service
    problem (caught by the service checks), NOT a stale leftover."""
    units = [
        "fleet-bus.service",
        "fleet-dashboard.service",
        "fleet-gateway.service",
        "fleet-gateway-esther0001.service",
        "fleet-gateway-claude.service",
        "fleet-gateway-pi.service",
        "hermes-gateway.service",
        "health-vector.service",
        "ollama.service",
    ]
    c = _run(monkeypatch, "orchestrator", _failed_lines(units))
    assert c is not None, "stale-units check must run"
    assert c["status"] == "PASS", (
        "canonical orchestrator units must not be reported stale, got %r" % c
    )


def test_langfuse_unit_is_stale(monkeypatch):
    """A failed steadfaste-fleet-langfuse.service must be flagged — it is not
    a canonical unit on any surveyed host (docker compose), so a unit file
    carrying that name is a genuine stale leftover."""
    c = _run(monkeypatch, "orchestrator",
             _failed_lines(["steadfaste-fleet-langfuse.service"]))
    assert c is not None and c["status"] == "FAIL", (
        "the langfuse exemption must be gone — a unit with that name is stale"
    )
    assert "steadfaste-fleet-langfuse.service" in c["detail"]


def test_server_role_flags_orchestrator_only_units(monkeypatch):
    """fleet-bus/fleet-dashboard are orchestrator-only; a server agent that
    has one in failed state carries a stale leftover, not a canonical unit."""
    c = _run(monkeypatch, "server",
             _failed_lines(["fleet-bus.service", "fleet-dashboard.service"]))
    assert c is not None and c["status"] == "FAIL", (
        "orchestrator-only units must be stale on a server agent"
    )
    assert "fleet-bus.service" in c["detail"]
    assert "fleet-dashboard.service" in c["detail"]


def test_server_canonical_units_not_stale(monkeypatch):
    """hermes-gateway/health-vector/ollama are canonical on server agents too."""
    c = _run(monkeypatch, "server",
             _failed_lines(["hermes-gateway.service",
                            "health-vector.service",
                            "ollama.service"]))
    assert c is not None and c["status"] == "PASS", (
        "canonical server units must not be reported stale, got %r" % c
    )


def test_disabled_unit_skipped(monkeypatch):
    """A disabled unit in failed state is the intended post-decommission state
    (regression guard for the existing skip)."""
    c = _run(monkeypatch, "orchestrator",
             _failed_lines(["com.old-legacy-autopilot.service"]),
             enabled=False)
    assert c is not None and c["status"] == "PASS", (
        "a DISABLED stale-looking unit is intentional and must PASS"
    )


def test_masked_unit_skipped(monkeypatch):
    """A masked unit in failed state (xdg-desktop-portal-gtk on moses) must be
    skipped, not reported (regression guard)."""
    c = _run(monkeypatch, "orchestrator",
             _failed_lines(["xdg-desktop-portal-gtk.service"], load="masked"))
    assert c is not None and c["status"] == "PASS", (
        "a MASKED unit must be skipped, got %r" % c
    )


def test_unknown_role_falls_closed(monkeypatch):
    """An unrecognised AGENT_ROLE yields an empty exempt set — every failed
    enabled unit is then flagged (fail-closed: conservative, never silent)."""
    c = _run(monkeypatch, "some-future-role",
             _failed_lines(["hermes-gateway.service", "mystery.service"]))
    assert c is not None and c["status"] == "FAIL", (
        "unknown role must not silently exempt units (fail-closed), got %r" % c
    )
    assert "mystery.service" in c["detail"]
    assert "hermes-gateway.service" in c["detail"]
