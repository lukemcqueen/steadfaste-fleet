"""Every fleet_doctor module must be registered in fleet-update.sh.

An unregistered module imports fine from the checkout but is absent from the
deployed copy, so the deployed doctor dies with ModuleNotFoundError.
"""
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "ops/scripts/manage/fleet_doctor"
UPDATE = (REPO / "ops/scripts/fleet-update.sh").read_text(encoding="utf-8")


def unregistered(text, names):
    return [n for n in names if f"fleet_doctor/{n}\"" not in text]


def test_every_doctor_module_is_registered():
    names = sorted(p.name for p in PKG.glob("*.py"))
    assert names
    assert unregistered(UPDATE, names) == []


def test_negative_control_detects_a_missing_registration():
    stripped = UPDATE.replace("fleet_doctor/mcp_identity.py\"", "")
    assert unregistered(stripped, ["mcp_identity.py"]) == ["mcp_identity.py"]
