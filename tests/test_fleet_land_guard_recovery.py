import os
import struct
import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from test_fleet_land import Host, git


@pytest.fixture
def land(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch).land


@pytest.mark.parametrize("processes, expected", [
    ([(20, 0, 200, 0), (110, 20, 300, 200), (120, 110, 400, 300)], True),
    ([(100, 20, 1000, 200)], False),  # the actual launcher is alive
    ([(120, 100, 400, 1000)], False),  # the launcher exited but a child escaped
    ([(20, 0, 200, 0), (120, 20, 400, 999)], False),  # original parent differs
    ([(1, 0, 1, 0), (120, 1, 400, 1)], False),  # launchd reparent
    ([(120, 110, 400, 300)], False),  # missing intermediate ancestor
    ([(20, 0, 200, 0)], False),  # recorded root is newer than the census
    ([], False),
])
def test_recovery_requires_positive_process_ancestry(land, processes, expected):
    assert land._darwin_generation_excluded(100, processes) is expected


@pytest.mark.parametrize("rows, expected", [
    ([(123, 1, 123, True)], False), ([], False), ([(123, 1, 123, False)], True), (None, True),
])
def test_live_probe_rechecks_the_process_table(land, rows, expected):
    tools = SimpleNamespace(_probe=lambda _: True, _proc_table=lambda: rows)
    assert land._live_process(tools, 123) is expected


@pytest.mark.parametrize("cwd", ["/this/.git", "", "/other/.git"])
def test_orphan_lookup_rechecks_liveness_and_preserves_lost_lineage(land, monkeypatch, cwd):
    monkeypatch.setattr(land, "_darwin_process_repo", lambda _: cwd)
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    # The same generation was seen in this checkout before changing directory.
    unresolved = {(124, 106)}
    checks = iter((True, False))
    ambiguous = land._darwin_ambiguous_orphans(
        [(123, 1, 123, False), (124, 1, 124, False)],
        (lambda pid: (106, 105) if pid == 124 else None, lambda _: True), lambda _: None,
        set(), {100}, set(), lambda pid: next(checks) if pid == 123 else True, set(), unresolved,
        repo_common="/this/.git")
    assert ambiguous == {124} and unresolved == {(124, 106)}


def test_guard_scopes_orphans_by_job_and_original_parent(land, monkeypatch):
    monkeypatch.setattr(land, "_darwin_process_repo", lambda pid: "/other/.git" if pid in (123, 125) else "/this/.git")
    rows = [(pid, 1, pid, False) for pid in range(123, 131)]
    ids = {123: (105, 1), 124: (106, 1), 125: (107, 100), 126: (108, 1), 130: (109, 1)}
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    known, unresolved = set(), set()
    ambiguous = land._darwin_ambiguous_orphans(
        rows, (ids.get, lambda _: True), lambda pid: "other-job" if pid == 123 else pid in {129, 130},
        known, {100}, set(), lambda _: True,
        set(), unresolved, repo_common="/this/.git")
    assert ambiguous == {124, 126, 127, 128, 129} and known == {125, 130}
    assert unresolved == {(124, 106), (126, 108), (127, None), (128, None), (129, None)}


def test_live_orphan_with_unreadable_checkout_remains_unresolved(land, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 2)

    monkeypatch.setattr(land.subprocess, "run", timeout)
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    unresolved = set()
    ambiguous = land._darwin_ambiguous_orphans(
        [(123, 1, 123, False)], (lambda _: (105, 1), lambda _: True),
        lambda _: False, set(), {100}, set(), lambda _: True, set(), unresolved,
        repo_common="/this/.git")
    assert ambiguous == {123} and unresolved == {(123, 105)}


@pytest.mark.parametrize("initial", [None, (105, 1)])
@pytest.mark.parametrize("alive", [True, False])
@pytest.mark.parametrize("checkout", [None, ""])
def test_missing_process_evidence_requires_a_live_pid(land, monkeypatch, initial, alive, checkout):
    identities = iter((initial, initial if checkout == "" and alive else None))
    monkeypatch.setattr(land, "_darwin_process_repo", lambda _: checkout)
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    unresolved = set()
    ambiguous = land._darwin_ambiguous_orphans(
        [(123, 1, 123, False)], (lambda _: next(identities, None), lambda _: True if initial else None),
        lambda _: None, set(), {100}, set(), lambda _: alive, set(), unresolved, repo_common="/this/.git")
    assert ambiguous == ({123} if alive else set())
    assert unresolved == ({(123, 105 if initial else None)} if alive else set())


def test_foreign_process_exiting_during_lookup_does_not_hold_the_release(land, monkeypatch):
    # A short-lived worker in a different checkout can exit between the
    # initial process table and the cwd lookup. Its PID is not job evidence.
    ids = {123: (105, 1), 124: (106, 1)}

    def lookup_repo(pid):
        ids.pop(pid, None)
        return None

    monkeypatch.setattr(land, "_darwin_process_repo", lookup_repo)
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    unresolved = {(124, 106)}
    ambiguous = land._darwin_ambiguous_orphans(
        [(123, 1, 123, False), (124, 1, 124, False), (125, 1, 125, False)],
        (ids.get, lambda _: True),
        lambda _: None, set(), {100}, set(), lambda pid: pid == 124, set(), unresolved,
        repo_common="/this/.git")
    assert ambiguous == {124}
    assert unresolved == {(124, 106)}


@pytest.mark.parametrize("identity", [None, (105, 104)])
def test_a_different_checkout_cannot_exclude_a_live_unmarked_child(land, monkeypatch, identity):
    monkeypatch.setattr(land, "_darwin_process_repo", lambda _: "/other/.git")
    foreign, unresolved = set(), set()
    ambiguous = land._darwin_ambiguous_orphans(
        [(123, 1, 123, False)], (lambda _: identity, lambda _: True), lambda _: None,
        set(), {100}, set(), lambda _: True, foreign, unresolved, repo_common="/this/.git")
    assert ambiguous == {123} and not foreign


def test_a_different_landing_job_does_not_hold_this_release(land, monkeypatch):
    rows = [(123, 1, 123, False), (124, 1, 124, False)]
    ids = {123: (105, 1), 124: (106, 1)}
    foreign, unresolved = set(), set()
    monkeypatch.setattr(land, "_darwin_launchd_jobs", lambda: set())
    ambiguous = land._darwin_ambiguous_orphans(
        rows, (ids.get, lambda _: True), lambda pid: "other-job" if pid == 123 else None,
        set(), {100}, set(), lambda _: True, foreign, unresolved)
    assert ambiguous == {124} and foreign == {105} and unresolved == {(124, 106)}


@pytest.mark.parametrize('certified', [True, False])
@pytest.mark.skipif(sys.platform != 'darwin', reason='uses the real Darwin guarded launcher')
def test_exited_guard_can_recheck_a_stale_orphan_report(land, tmp_path, monkeypatch, certified):
    path = tmp_path / 'hold'
    lookups = []

    def stale_report(_rows, _lookup, _marker, _known, _related, _baseline, _live, _foreign, unresolved):
        unresolved.add((999999, None))
        return set()

    def fresh_census(root):
        lookups.append(root)
        return certified

    monkeypatch.setattr(land, '_darwin_ambiguous_orphans', stale_report)
    monkeypatch.setattr(land, '_darwin_job_gone', fresh_census)
    with path.open('a+') as held:
        land._arm_process_hold(held.fileno())
        result = land._guard_command(['/bin/sh', '-c', 'exit 7'], 5, True, held.fileno())
    assert result == (7 if certified else 125)
    assert lookups and lookups[0] > 1
    assert bool(path.read_bytes()) is not certified


@pytest.mark.parametrize("scenario", ["stable", "forked", "missing", "unreadable"])
def test_census_requires_stable_birth_fence_and_complete_read(land, monkeypatch, scenario):
    current = os.getpid()
    witness_pid = current + 1
    known = [(20, 2, 200, 100), (30, 20, 300, 200)]
    generations = iter([30, 32 if scenario == "forked" else 31])

    @contextmanager
    def witness(_proc_info):
        yield witness_pid, next(generations)

    def proc_info(pid, _flavor, _flags, data, length):
        if scenario == "unreadable" and pid == current:
            return 0
        struct.pack_into("=QQii", data, 16, *known[pid == witness_pid])
        return length

    monkeypatch.setattr(land, "_darwin_birth_witness", witness)
    pids = [witness_pid] if scenario == "missing" else [current, witness_pid]
    monkeypatch.setattr(land, "_darwin_pid_snapshot", lambda: pids)
    assert land._darwin_fenced_census(proc_info) == (known if scenario == "stable" else None)


@pytest.mark.parametrize("fresh_census", [True, False])
def test_same_boot_recovery_requires_versioned_evidence(land, tmp_path, monkeypatch, fresh_census):
    path = tmp_path / "hold"
    monkeypatch.setattr(land, "_boot_identity", lambda: "same-boot")
    monkeypatch.setattr(land.sys, "platform", "darwin")
    calls = []

    def census(root_generation):
        calls.append(root_generation)
        return fresh_census

    monkeypatch.setattr(land, "_darwin_job_gone", census)
    for payload in ('{"boot":"same-boot"}', '{"boot":"same-boot","darwin_root":true}',
                    '{"boot":"same-boot","boot":"another-boot"}', '{'):
        path.write_text(payload)
        with path.open("a+") as lock:
            assert land._process_hold_pending(lock)
        assert path.read_text() == payload
    assert calls == []
    path.write_text('{"boot":"same-boot","darwin_root":100}')
    with path.open("a+") as lock:
        assert land._process_hold_pending(lock) is not fresh_census
    assert calls == [100]
    assert bool(path.read_text()) is not fresh_census


@pytest.mark.skipif(sys.platform != "darwin", reason="uses Darwin process generation IDs")
def test_real_census_clears_the_hold_only_after_launcher_exit(land, tmp_path):
    boot = land._boot_identity()
    assert boot
    path = tmp_path / "hold"
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as launcher:
        try:
            root, _ = land._darwin_process_identity()[0](launcher.pid)
            with path.open("a+") as held:
                land._write_process_hold(held.fileno(), {"boot": boot, "darwin_root": root})
                assert land._process_hold_pending(held)
        finally:
            launcher.stdin.close()
    with path.open("a+") as held:
        for _ in range(12):
            if not land._process_hold_pending(held):
                assert path.read_bytes() == b""
                break
        else:
            pytest.fail("the real Darwin census never cleared the exited launcher's hold")


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the Darwin launcher pipe")
def test_launcher_cannot_execute_when_the_hold_fsync_fails(land, tmp_path, monkeypatch):
    ready = tmp_path / "executed"
    lock = tmp_path / "hold"
    command = [sys.executable, "-c", 'import sys; open(sys.argv[1], "w").close()', str(ready)]
    with lock.open("a+") as held:
        land._arm_process_hold(held.fileno())

        def fail_sync(_fd):
            raise OSError("fixture fsync failure")

        monkeypatch.setattr(os, "fsync", fail_sync)
        with pytest.raises(land.JobNotStarted):
            land._start_guarded_job(command, held.fileno())
    assert not ready.exists()


def test_recovery_does_not_reuse_full_evidence_for_changed_candidate(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    base = git(host.main, "rev-parse", "HEAD")
    candidate = host.branch("candidate", line=1)
    tested_tip = git(candidate, "rev-parse", "HEAD")
    receipt = host.test_receipt(candidate)
    checker = host.land._lib("test-receipt-check")
    assert checker.scan(host.state, host.main.name, candidate, base, tested_tip, True)[0] == receipt
    changed_tip = host.commit(candidate, "shared.py", "different production behavior\n")
    assert not checker.scan(host.state, host.main.name, candidate, base, changed_tip, True)[0]
