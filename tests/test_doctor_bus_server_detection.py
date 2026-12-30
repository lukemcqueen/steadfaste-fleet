"""The doctor decides "this host runs the bus server" from the server's own command line.

It used `pgrep -f fleet_bus`, so any process that named a fleet_bus file (a test run of
tests/test_fleet_bus_bridge.py) could make "Agent Bus (direct)" FAIL and block every push
from the host (2026-12-30).
"""
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))

from fleet_doctor import helpers  # noqa: E402


def _unit_command():
    unit = (REPO / "ops/install/deploy/fleet-bus.service").read_text(encoding="utf-8")
    return re.search(r"^ExecStart=(.+)$", unit, re.M).group(1).replace("%h", "/srv/agent")


@pytest.mark.parametrize("command", [
    _unit_command(),
    "/usr/bin/python3.12 /srv/agent/venv/bin/uvicorn fleet_bus.server:app --port 8903",
    "/opt/Python.app/Contents/MacOS/Python -m uvicorn fleet_bus.server:app",
])
def test_the_real_server_is_found(monkeypatch, command):
    monkeypatch.setattr(helpers, "run_bg", lambda *a, **k: f"/sbin/launchd\n{command}\n")
    assert helpers.bus_server_running()


@pytest.mark.parametrize("command", [
    "python3 -m pytest tests/test_fleet_bus_bridge.py -q",
    "vim core/fleet_bus/server.py",
    "/bin/zsh -c python3 -m uvicorn fleet_bus.server:app",
    "pgrep -f fleet_bus.server",
    "python3 -m uvicorn other.server:app",
    "",
])
def test_a_process_that_only_mentions_the_bus_is_not_a_server(monkeypatch, command):
    """Known-bad cases: the old check took the first four for a running server."""
    monkeypatch.setattr(helpers, "run_bg", lambda *a, **k: f"/sbin/launchd\n{command}\n")
    assert not helpers.bus_server_running()


def test_no_process_list_is_not_a_server(monkeypatch):
    monkeypatch.setattr(helpers, "run_bg", lambda *a, **k: None)
    assert not helpers.bus_server_running()


def test_the_doctor_uses_this_detector_for_every_bus_check():
    src = (REPO / "ops/scripts/manage/fleet_doctor/checks.py").read_text(encoding="utf-8")
    assert src.count("bus_server_running()") == 2
    assert not re.search(r"pgrep[^\n]*fleet_bus|process_running\(", src)
