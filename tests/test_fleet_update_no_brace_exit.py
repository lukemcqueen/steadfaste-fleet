"""fleet-update.sh must never `exit` inside a `{ ...; }` group in its main flow.

Cycle 12092: the materialize-fleet-model step was wrapped as `if ! { ...; exit "$rc"; }; then`.
Braces run in the CURRENT shell, so `exit` ended the whole update after that step on every
host (even rc=0) — the harness installer loop (MCP wiring, Claude governance and usage
defaults), stale-lock cleanup and every later step silently never ran from 2026-11-23.
A subshell `( ... )` is the correct form."""
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"


def _brace_groups_with_exit(text):
    hits = []
    for m in re.finditer(r"if\s+!\s*\{\n(.*?)\n\s*\};\s*then", text, re.S):
        if re.search(r"^\s*exit\b", m.group(1), re.M):
            hits.append(text[: m.start()].count("\n") + 1)
    return hits


def test_no_exit_inside_brace_group():
    assert _brace_groups_with_exit(UPDATE.read_text()) == []


def test_detector_catches_the_bug_shape():
    bad = 'if ! {\n  out=$(x)\n  exit "$rc"\n}; then\n  warn y\nfi\n'
    assert _brace_groups_with_exit(bad) == [1]


def test_materialize_step_continues_the_script(tmp_path):
    """Run the fixed block shape for real: a later line must still execute."""
    block = UPDATE.read_text()
    start = block.index('if [[ -f "${FLEET_DEPLOY_HOME}/scripts/materialize-fleet-model.sh" ]]; then')
    end = block.index("\n  fi\n", block.index("materialize-fleet-model.sh not deployed", start)) + len("\n  fi\n")
    deploy = tmp_path / "deploy"
    (deploy / "scripts").mkdir(parents=True)
    (deploy / "scripts" / "materialize-fleet-model.sh").write_text("echo materialized\nexit 0\n")
    script = ("set -uo pipefail\nwarn(){ echo \"WARN $*\"; }\nFLEET_DEPLOY_HOME=%s\n%s\necho AFTER\n"
              % (deploy, block[start:end]))
    out = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True)
    assert "AFTER" in out.stdout, out.stdout + out.stderr
