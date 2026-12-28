#!/usr/bin/env python3
"""send-skill-report.py — run the skill collector and pass on its result.

agent-collect-skills.sh scans the skills AND sends the report. Until 2026-12-28
this script ran it with its output hidden and then sent a second, unsplit report
of its own, without the skills' text. It stays as a name to call; there is one
sender.
"""
import os
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
NAME = "agent-collect-skills.sh"
REPO = Path(os.environ.get("FLEET_REPO") or HOME / "steadfaste-fleet")
DEPLOYED = Path(os.environ.get("FLEET_DEPLOY_HOME") or HOME / ".steadfaste-fleet")


def main() -> int:
    for script in (REPO / "ops" / "scripts" / "manage" / NAME, DEPLOYED / "scripts" / NAME):
        if script.exists():
            return subprocess.run(["bash", str(script)]).returncode
    print(f"❌ {NAME} not found in {REPO} or {DEPLOYED}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
