"""A host that declares FLEET_SERVES_HTTP=0 (a dev box with no server) skips the nginx checks.

Known-bad case: without the declaration the same host still gets the nginx checks, so a real server
cannot lose them by accident.
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
sys.path.insert(0, str(REPO / "ops" / "scripts"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("FLEET_SERVES_HTTP", raising=False)


def _file(tmp_path, text):
    f = tmp_path / "agent.env"
    f.write_text(text)
    return f


@pytest.mark.parametrize("v", ["0", "false", "no", "off", '"0"'])
def test_declared_off(tmp_path, v):
    assert checks.host_serves_http(_file(tmp_path, f"AGENT_NAME=titus\nFLEET_SERVES_HTTP={v}\n")) is False


def test_default_and_other_values_serve(tmp_path):
    assert checks.host_serves_http(tmp_path / "missing") is True
    assert checks.host_serves_http(_file(tmp_path, "AGENT_NAME=x\n")) is True
    assert checks.host_serves_http(_file(tmp_path, "FLEET_SERVES_HTTP=1\n")) is True


def test_env_var_overrides_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_SERVES_HTTP", "0")
    assert checks.host_serves_http(_file(tmp_path, "FLEET_SERVES_HTTP=1\n")) is False


def test_check_nginx_skips_with_info_when_declared(monkeypatch):
    monkeypatch.setenv("FLEET_SERVES_HTTP", "0")
    res = Results()
    checks.check_nginx(res)
    assert "FLEET_SERVES_HTTP=0" in res.checks[0]["detail"]
    assert [(c["name"], c["status"]) for c in res.checks] == [("Nginx config", "INFO")]


def test_check_nginx_still_runs_without_declaration(monkeypatch):
    monkeypatch.setattr(checks, "host_serves_http", lambda env_file=None: True)
    res = Results()
    checks.check_nginx(res)
    assert res.checks, "check_nginx recorded nothing"
    assert not any("FLEET_SERVES_HTTP" in c["detail"] for c in res.checks)
