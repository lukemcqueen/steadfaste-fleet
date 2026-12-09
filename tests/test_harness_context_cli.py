"""fleet harness finds the repo's own fleet-context.py wherever the repo is cloned (cycle 12108).

context_cli() looked for it at <repo>/ops/fleet-context.py (one level too high), so
`fleet harness verify` reported "store: CLI not found ... result: FAIL" on any host where the
repo is not at ~/steadfaste-fleet and the fleet is not yet deployed — e.g. a fresh Linux agent
installing from a clone elsewhere. Found by running the suite in a clean Debian container.
"""
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "ops" / "scripts" / "fleet" / "harness.py"


def _load():
    spec = importlib.util.spec_from_file_location("fleet_harness_under_test", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_copy_is_found_without_a_deployment(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_CONTEXT_CLI", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/steadfaste-fleet, no ~/.steadfaste-fleet
    h = _load()
    monkeypatch.setattr(h.Path, "home", classmethod(lambda cls: tmp_path))
    assert h.context_cli() == REPO / "ops" / "scripts" / "fleet-context.py"
