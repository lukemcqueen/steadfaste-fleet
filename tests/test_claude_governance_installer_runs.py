"""Run tests/test_claude_governance_installer.sh under pytest.

Nothing else ran that shell test, so a regression in the installer (every deploy writing
a second definition of the fleet MCP servers) went unseen until the doctor warned.
"""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).with_name("test_claude_governance_installer.sh")


def test_claude_governance_installer_shell_suite():
    run = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=300)
    assert run.returncode == 0 and "ALL PASS" in run.stdout, run.stdout + run.stderr
