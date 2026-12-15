"""Run the watchdog fault-injection suite under pytest.

tests/test_mcp_health_watchdog.py is a script (its own check() harness, `N/N scenarios passed`),
so pytest collected nothing from it and nothing else ran it: its scenarios, including the one that
keeps the managed `time` server named in a failure alert, could rot unseen. This runs it.
"""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_watchdog_fault_injection_scenarios_all_pass():
    env = dict(os.environ, PYTHONPATH=str(REPO / "ops" / "scripts"))
    r = subprocess.run([sys.executable, str(REPO / "tests" / "test_mcp_health_watchdog.py")],
                       capture_output=True, text=True, env=env, timeout=300)
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    assert "scenarios passed" in r.stdout, r.stdout[-500:]
