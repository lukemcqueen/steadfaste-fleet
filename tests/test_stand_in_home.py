"""The suite cannot reach this host's live governance store (tests/plugins/stand_in_home.py)."""
import os
import shutil
import subprocess
import sys
import threading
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
    subprocess.run([Path.home() / ".hermes/bin/hermes"], check=True)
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
    # As Hermes does: it rewrites its own launcher with the path at which it sees its Python.
    launcher = home / ".hermes/bin/hermes"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(f'#!/bin/sh\n[ -n "${stand_in_home.HERMES_FIXED}" ] || {{ echo "exec $HOME/python" > "$0"; exit; }}\n')
    launcher.chmod(0o755)
    for name in stand_in_home.LIVE:
        (home / ".hermes" / name).symlink_to(home / FLEET / name)
    killed, going = (home / ".cache" / f"{stand_in_home.PREFIX}{n}" for n in ("killed", "going"))
    for old in (killed, going):
        old.mkdir(parents=True)
        (old / stand_in_home.LOCK).touch()
    held = stand_in_home._locked(going)
    before = {k: v for k, v in _tree(home).items() if ".cache" not in k}
    env = dict(os.environ)
    env.pop(stand_in_home.HERMES_FIXED, None)       # this run has it; the inner run must set its own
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


def test_two_runs_that_start_together_each_keep_their_home(tmp_path, monkeypatch):
    """Known-bad: unless making a home is one run at a time, the second run deletes the first one's new home."""
    real_locked, made, second = stand_in_home._locked, [], []

    def locked(home):
        if not second:                              # the first run is about to lock the home it just made
            second.append(threading.Thread(target=lambda: made.append(stand_in_home._make(tmp_path))))
            second[0].start()
            second[0].join(1)
        return real_locked(home)

    monkeypatch.setattr(stand_in_home, "_locked", locked)
    made.append(stand_in_home._make(tmp_path))
    second[0].join(10)
    assert len({home for home, _ in made}) == 2
    assert all(lock and (home / stand_in_home.LOCK).exists() for home, lock in made)
    for _, lock in made:
        lock.close()


def test_a_home_that_cannot_hold_a_stand_in_stops_the_run_with_the_reason(tmp_path, monkeypatch):
    (tmp_path / ".cache").write_text("a file")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(stand_in_home.REAL_HOME_ENV)
    with pytest.raises(pytest.UsageError, match="stand-in home cannot be made"):
        stand_in_home.isolate(None)
    assert Path.home() == tmp_path


# Hermes' own start-up decision, with every step that writes replaced by a note.
HERMES_START = '''
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from hermes_cli import venv_sync
did = []
for step in ("publish_launchers", "_finish_source_update", "_sync_source_dependencies"):
    assert hasattr(venv_sync, step), step
    setattr(venv_sync, step, lambda *a, _step=step, **k: did.append(_step))
sys.argv = [str(root / "hermes")]
venv_sync.prepare_launch(root, ["config"])
print("did", did)
'''


def test_the_installed_hermes_writes_nothing_when_a_test_starts_it():
    hermes = Path.home() / ".hermes"
    root = (hermes / "hermes-agent").resolve()
    # by its real path, as the launcher starts it
    pythons = sorted((stand_in_home.real_home() / ".hermes/tools").glob("python-3*/bin/python3"))
    if not (root / "hermes_cli/venv_sync.py").is_file() or not pythons:
        pytest.skip("no Hermes with its own Python on this host")

    def start(env):
        r = subprocess.run([pythons[-1], "-B", "-c", HERMES_START, root], env=env, capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0 and r.stdout.startswith("did ["), r.stdout + r.stderr
        return r.stdout.strip()

    unprotected = start({k: v for k, v in os.environ.items() if k != stand_in_home.HERMES_FIXED})
    if unprotected == "did []":
        pytest.skip("this Hermes writes nothing at start even without the setting, so there is nothing to prove")
    assert start(dict(os.environ)) == "did []", unprotected


def test_this_run_is_isolated():
    fleet = Path.home() / FLEET
    assert Path.home() != stand_in_home.real_home()
    for name in stand_in_home.LIVE:
        assert (fleet / name).resolve() != (stand_in_home.real_home() / FLEET / name).resolve()
