"""The suite cannot reach this host's live governance store (tests/plugins/stand_in_home.py)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import stand_in_home

REPO = Path(__file__).resolve().parent.parent
FLEET = ".steadfaste-fleet"

# What a careless test does: load the server with no sandbox at all, and write through every default it has.
CARELESS = '''
import importlib.util, os, subprocess, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("server", {server!r})
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
FLEET = Path.home() / ".steadfaste-fleet"

def test_careless():
    assert (FLEET / "scripts/tool.sh").read_text() == "deployed"
    server._db().close()
    assert Path(server.LOOP_DB).is_file()
    for sub in ("data", "state", "logs"):
        subprocess.run(["bash", "-c", f"echo x > ~/.steadfaste-fleet/{{sub}}/from-a-subprocess"], check=True)
        subprocess.run(["bash", "-c", f"echo x > ~/.hermes/{{sub}}/by-another-name"], check=True)
    assert not [k for k in os.environ if k in ("GOVERNANCE_STATE_DIR", "LOOP_GOV_DB", "STEADFASTE_STATE_DIR")]
'''


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and not {"heavy-slots", "test-receipts"} & set(p.parts)}


@pytest.mark.parametrize("where, workers", [("tests", 0), ("core/governance/tests", 0), ("tests", 2)])
def test_known_bad_a_careless_test_leaves_the_live_fleet_directory_alone(tmp_path, where, workers):
    if workers:
        pytest.importorskip("xdist")
    home, suite = tmp_path / "home", tmp_path / "repo"
    for rel, text in {"scripts/tool.sh": "deployed", "data/loop-governance.db": "live", "state/lock": "live",
                      "logs/loop-governance.log": "live"}.items():
        path = home / FLEET / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (suite / where).mkdir(parents=True)
    shutil.copy2(REPO / where / "conftest.py", suite / where)
    (suite / where / "test_careless.py").write_text(
        CARELESS.format(server=str(REPO / "mcp-servers/loop-gov-mcp.py")))
    (suite / "pytest.ini").write_text(f"[pytest]\npythonpath = {REPO}/tests/plugins\n")
    (home / ".hermes").mkdir()
    for name in stand_in_home.LIVE:
        (home / ".hermes" / name).symlink_to(home / FLEET / name)
    killed, going = (home / ".cache" / f"{stand_in_home.PREFIX}{n}" for n in ("killed", "going"))
    for old in (killed, going):
        old.mkdir(parents=True)
        (old / stand_in_home.LOCK).touch()
    held = stand_in_home._locked(going)
    before = {k: v for k, v in _tree(home).items() if ".cache" not in k}
    env = dict(os.environ)
    env.update(HOME=str(home), GOVERNANCE_STATE_DIR=str(home / FLEET / "state"),
               STEADFASTE_STATE_DIR=str(home / FLEET / "state"), LOOP_GOV_DB=str(home / FLEET / "data/loop-governance.db"),
               # set but HOME is the real one: a leftover, which must not switch the isolation off
               **{stand_in_home.REAL_HOME_ENV: str(home)})
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", where,
                        *(["-n", str(workers)] if workers else [])],
                       cwd=suite, env=env, capture_output=True, text=True, timeout=110)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr
    assert {k: v for k, v in _tree(home).items() if ".cache" not in k} == before
    held.close()
    assert list((home / ".cache").iterdir()) == [going], "only the home of a run that is still going stays"


def test_a_home_that_cannot_hold_a_stand_in_stops_the_run_with_the_reason(tmp_path, monkeypatch):
    (tmp_path / ".cache").write_text("a file")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(stand_in_home.REAL_HOME_ENV)
    with pytest.raises(pytest.UsageError, match="stand-in home cannot be made"):
        stand_in_home.isolate(None)
    assert Path.home() == tmp_path


def test_this_run_is_isolated():
    fleet = Path.home() / FLEET
    assert Path.home() != stand_in_home.real_home()
    for name in stand_in_home.LIVE:
        assert (fleet / name).resolve() != (stand_in_home.real_home() / FLEET / name).resolve()
