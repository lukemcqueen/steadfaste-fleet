"""The suite's own home directory: this host's home, except that the fleet's live data, state and logs are not in it.

Every script finds ~/.steadfaste-fleet through HOME, most of them while they are being imported. So a test that loaded a
script and forgot one path wrote to the live governance store: a full run on 2026-12-30 opened the real
loop-governance.db from 12 test files, added review events, rotated the real log away and overwrote the stamp of the
running governance daemon. conftest.py calls isolate() before any test module is imported, and tests started as
subprocesses inherit it.

The stand-in links to everything the real home has (git config, checkout, deployed scripts, interpreter), so what a test
can READ of a deployed fleet is unchanged. Only LIVE starts empty. HOST_WIDE stays shared: the slots and the test
receipts belong to the run, not to its tests.

Not covered: a script that takes the home from the password database, a test that writes elsewhere below the home, a
test that starts the real `hermes` with an environment of its own that lacks HERMES_FIXED, and a test file run as a script (`python3 tests/test_x.py`, `bash tests/x.sh`), which loads no conftest.
"""
import fcntl
import os
import shutil
import tempfile
from pathlib import Path

import pytest

FLEET = ".steadfaste-fleet"
LIVE = ("data", "state", "logs")
HOST_WIDE = ("heavy-slots", "test-receipts")
REAL_HOME_ENV = "STEADFASTE_REAL_HOME"      # the home the run started with
PREFIX, LOCK = "fleet-suite-home-", ".suite-home.lock"
RECEIPTS_ENV = "STEADFASTE_STATE_DIR"       # moves the run's own receipts too, so its value is followed, then cleared
# These outrank HOME in one script or another. A test that needs one sets it itself.
OUTRANK_HOME = ("FLEET_DEPLOY_HOME", "GOVERNANCE_STATE_DIR", "FLEET_GOVERNANCE_STATE_DIR", "REVIEW_STATE_DIR",
                "REVIEW_DB_PATH", "LOOP_GOV_DB", "SCORE_DB_PATH", "REFUSALS_LOG", RECEIPTS_ENV)
# Hermes rewrites its launcher when its Python has another path than last time. Seen from here it has (.hermes is made
# of links), so a test that started `hermes` could leave the host's own command pointing into this home, which is then
# deleted (2026-12-30). With this set, Hermes repairs, installs and publishes nothing when it starts.
HERMES_FIXED = "HERMES_DISABLE_LAZY_INSTALLS"


def real_home() -> Path:
    """For the rare test whose subject IS this host (read only)."""
    return Path(os.environ.get(REAL_HOME_ENV) or Path.home())


def build(real: Path, home: Path) -> None:
    live = {(real / FLEET / name).resolve(): home / FLEET / name for name in LIVE}

    def link_all(rel, leave_out=()):
        if not (real / rel).is_dir():
            return
        (home / rel).mkdir(exist_ok=True)
        for entry in (real / rel).iterdir():
            if entry.name in leave_out:
                continue
            # Some hosts have other names for the live directories (~/.hermes/state, docs/symlink-policy.md).
            there = entry.resolve()
            root = next((r for r in live if there == r or r in there.parents), None)
            (home / rel / entry.name).symlink_to(live[root] / there.relative_to(root) if root else entry)

    for name in LIVE:
        (home / FLEET / name).mkdir(parents=True)
    link_all("", (FLEET, ".hermes"))
    link_all(".hermes")
    link_all(FLEET, LIVE)
    state = real / FLEET / "state"
    for name in HOST_WIDE:
        shared = (Path(os.environ.get(RECEIPTS_ENV) or state) if name == "test-receipts" else state) / name
        shared.mkdir(parents=True, exist_ok=True)
        (home / FLEET / "state" / name).symlink_to(shared.absolute())


def _locked(home: Path):
    """The open lock file of a stand-in home, or None when a run that is still going holds it."""
    handle = open(home / LOCK, "r+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def _make(real: Path):
    """An empty, locked directory for this run. Not below /tmp: the enforcer treats that as scratch, which no home is."""
    cache = real / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    # One run at a time: a new home has no lock yet when it appears, so a run that starts at the same moment would take
    # it for a killed run's and delete it.
    making = os.open(cache, os.O_RDONLY)
    try:
        fcntl.flock(making, fcntl.LOCK_EX)
        # A killed run could not remove its own. The lock says whether a run is alive; a pid would not, because a run
        # in a container that shares this home has pids of its own.
        for old in cache.glob(PREFIX + "*"):
            try:
                lock = _locked(old)
            except OSError:
                continue                            # not ours to judge
            if lock:
                shutil.rmtree(old, ignore_errors=True)
                lock.close()
        home = Path(tempfile.mkdtemp(prefix=PREFIX, dir=cache))
        (home / LOCK).touch()
        return home, _locked(home)
    finally:
        os.close(making)


def isolate(config) -> None:
    """Move this pytest process, and what it starts, to a stand-in home until the run ends."""
    # Already isolated: a pytest-xdist worker (one home for the whole run, because its path is part of some test ids,
    # which must be equal in all workers), or a pytest started BY a test, which keeps the home that test gave it.
    if os.environ.get(REAL_HOME_ENV) not in (None, "", str(Path.home())):
        return
    before = {k: os.environ.get(k) for k in ("HOME", REAL_HOME_ENV, HERMES_FIXED, *OUTRANK_HOME)}
    real = Path.home()
    try:
        home, lock = _make(real)
        build(real, home)
    except OSError as exc:
        raise pytest.UsageError(f"no test runs on the live home, and a stand-in home cannot be made in "
                                f"{real}/.cache: {exc}")
    for key in OUTRANK_HOME:
        os.environ.pop(key, None)
    os.environ.update({"HOME": str(home), REAL_HOME_ENV: str(real), HERMES_FIXED: "1"})

    def restore():
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(home, ignore_errors=True)      # removes the links, never what they point to
        if lock:
            lock.close()

    config.add_cleanup(restore)
