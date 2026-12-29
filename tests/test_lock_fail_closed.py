#!/usr/bin/env python3
"""Fail-closed lock check (AC-5): which governance lock authorises a write.

    python3 tests/test_lock_fail_closed.py     # exit 0 = pass, 1 = fail; needs no pytest

Two callers, one set of checks:

  pytest           judges the REPO's enforcer, so a change is tested before it is deployed.
  run directly     judges the repo's enforcer AND the DEPLOYED one (the code that actually
                   runs on this host), so a deploy that failed to propagate is caught here.

Hermetic: every lock is written to a temp state dir. It used to borrow a live lock of the host, so
the result depended on which sessions were open: with the last one held on another repo the
enforcer rightly refused it and this test failed (2026-12-28).
"""
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENFORCER = REPO / "plugins/governance-enforcer/__init__.py"
DEPLOYED = Path.home() / ".hermes/plugins/governance-enforcer/__init__.py"

SID = "20260101_000000_deadbeef"

failures = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got} want={want}")
    if not ok:
        failures.append(name)


def load(path):
    spec = importlib.util.spec_from_file_location("enf_under_test", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def lock_naming(repo, **changes):
    """A live lock on `repo`. The purge deletes a lock without ttl_seconds or timestamps as stale
    before any phase sees it, so every one of these fields is needed. The slug matches no real
    repo: only the path can grant."""
    lock = {"task_id": "lock-fail-closed-fixture", "session_id": SID,
            "repo_slug": "slug-that-does-not-match", "repo_path": str(repo),
            "ttl_seconds": 7200, "started_at": "2099-01-01T00:00:00Z",
            "heartbeat_at": "2099-01-01T00:00:00Z"}
    lock.update(changes)
    return lock


def lock_checks(enforcer):
    """Every property, against one enforcer. Each case has its own state dir: the enforcer deletes
    locks it judges stale, so a shared dir would let one case change the next."""
    m = load(enforcer)
    tmp = Path(tempfile.mkdtemp(prefix="lockfc-"))
    try:
        target, other = tmp / "target", tmp / "other"
        target.mkdir()
        other.mkdir()

        def ask(session, repo, lock=None):
            state = Path(tempfile.mkdtemp(prefix="state-", dir=tmp))
            if lock is not None:
                (state / f".governance-{SID}.json").write_text(json.dumps(lock))
            m.GOVERNANCE_STATE_DIR = state
            return m._has_governance_lock(session, str(repo))

        # 1. THE property: no lock -> refuse. A regression here means writes proceed
        #    ungated, which is the one outcome the whole mechanism exists to prevent.
        check("missing lock refuses (fail-closed)", ask("no-such-session-xyz", target), False)

        # 2. Phase 1, the normal path: this session's lock, on this repo.
        check("exact session id honoured", ask(SID, target, lock_naming(target)), True)
        # The same session's lock on ANOTHER repo proves the session, not the scope.
        check("exact session id refused when its lock names another repo",
              ask(SID, target, lock_naming(other)), False)
        check("an expired lock refuses",
              ask(SID, target, lock_naming(target, started_at="2020-01-01T00:00:00Z",
                                           heartbeat_at="2020-01-01T00:00:00Z")), False)
        # 3. a foreign/partial id must NOT be honoured (no cross-session bleed)
        check("foreign id refused", ask(SID.split("_")[-1], target, lock_naming(target)), False)

        # 4. Phase 2 is reached with an UNRELATED session id, which Phase 1 (exact filename)
        #    cannot match. With a session id on both sides the cross-session guard refuses first;
        #    the repo_path match grants only a legacy lock that carries NO session id.
        check("Phase 2 refuses a different session in the same repo (guard holds)",
              ask("unrelated-session-id", target, lock_naming(target)), False)
        legacy = lock_naming(target)
        del legacy["session_id"]
        check("Phase 2 OR grants a session-less legacy lock on repo_path match",
              ask("unrelated-session-id", target, legacy), True)
        check("Phase 2 OR still refuses a different repo",
              ask("unrelated-session-id", other, legacy), False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_lock_check_fails_closed():
    failures.clear()
    lock_checks(ENFORCER)
    assert failures == []


def main():
    print(f"── repo copy: {ENFORCER}")
    lock_checks(ENFORCER)
    print(f"── deployed copy: {DEPLOYED}")
    if DEPLOYED.exists():
        lock_checks(DEPLOYED)
    else:
        print("FAIL  deployed enforcer missing")
        failures.append("deployed enforcer missing")

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {failures}")
        return 1
    print("RESULT: ALL PASS - the lock check fails closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
