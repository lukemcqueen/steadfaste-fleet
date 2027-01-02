import json
import os
import struct
import subprocess
import sys
from contextlib import contextmanager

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


def test_recovery_audits_before_resuming_the_existing_release(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    land = host.land
    repo = land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    hold = {"boot": "current", "darwin_root": 100}
    path = repo.dir / "run.lock"
    path.write_text(json.dumps(hold))
    land.write_json(repo.in_flight, {"base": "old", "tip": "new", "attempt_id": "attempt"})
    monkeypatch.setattr(land.sys, "platform", "darwin")
    monkeypatch.setattr(land, "_boot_identity", lambda: "current")
    monkeypatch.setattr(land, "_darwin_job_gone", lambda _: {"method": "fenced-ancestry"})
    resumed = []

    def resume(worker):
        assert not path.read_bytes()
        audit, = repo.dir.glob("process-recovery-*.json")
        record = json.loads(audit.read_text())
        assert record["hold"] == hold
        assert record["push"]["attempt_id"] == "attempt"
        assert record["proof"]["method"] == "fenced-ancestry"
        resumed.append(worker.repo)

    monkeypatch.setattr(land.Landing, "main", resume)
    assert land.run(repo, False) == 0
    assert resumed == [repo]
    assert land.read_json(repo.in_flight)["tip"] == "new"


def test_failed_recovery_audit_keeps_the_marker(land, tmp_path, monkeypatch):
    path = tmp_path / "run.lock"
    original = '{"boot":"current","darwin_root":100}'
    path.write_text(original)
    monkeypatch.setattr(land.sys, "platform", "darwin")
    monkeypatch.setattr(land, "_boot_identity", lambda: "current")
    monkeypatch.setattr(land, "_darwin_job_gone", lambda _: {"method": "fenced-ancestry"})
    monkeypatch.setattr(land.os, "fsync", lambda _: (_ for _ in ()).throw(OSError("disk full")))
    with path.open("a+") as lock:
        assert land._process_hold_pending(lock)
    assert path.read_text() == original


@pytest.mark.skipif(sys.platform != "darwin", reason="uses an actual Darwin process generation")
def test_recovered_push_is_reconciled_once_without_overwriting_live_work(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    land = host.land
    topic = host.branch("accepted", 1)
    host.close(topic)
    repo = land.Repo(host.main)
    base = git(host.origin, "rev-parse", "main")
    tip = git(topic, "rev-parse", "HEAD")
    git(topic, "push", "-q", "origin", f"{tip}:refs/heads/main")
    land.write_json(repo.in_flight, {"base": base, "tip": tip, "branches": ["accepted"],
                                     "candidates": [{"branch": "accepted", "tip": tip}], "repo": str(host.main)})
    dirty = host.main / "peer.txt"
    dirty.write_text("peer work")
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as job:
        generation, _ = land._darwin_process_identity()[0](job.pid)
        with (repo.dir / "run.lock").open("a+") as lock:
            land._write_process_hold(lock.fileno(), {"boot": land._boot_identity(), "darwin_root": generation})
        assert land.run(repo, False) == 0
        assert repo.in_flight.is_file() and not list(repo.dir.glob("process-recovery-*.json"))
        job.stdin.close()
    host.started.clear()
    assert land.sweep() == 0 and host.started == [("--if-idle",)]
    for _ in range(12):
        assert land.run(repo, False) == 0
        if repo.pending_deployment.is_file():
            break
    assert not repo.in_flight.exists()
    assert dirty.read_text() == "peer work" and git(host.main, "rev-parse", "HEAD") == base
    dirty.unlink()
    assert host.run()["deployment"]["status"] == "verified"
    assert git(host.main, "rev-parse", "HEAD") == tip
    assert git(host.origin, "rev-parse", "main") == tip and not host.runs()
    records = [json.loads(p.read_text()) for p in repo.dir.glob("process-recovery-*.json")]
    assert sum(r["hold"]["darwin_root"] == generation and r["push"]["tip"] == tip for r in records) == 1


@pytest.mark.parametrize("rows, expected", [
    ([(1, 0, 1, 0), (120, 1, 300, 1)], True),
    ([(1, 0, 1, 0), (100, 1, 200, 1), (120, 1, 300, 1)], False),
    ([(1, 0, 1, 0), (120, 100, 300, 200)], False),
    ([(1, 0, 1, 0), (120, 1, 300, 1), (130, 120, 400, 300)], False),
    ([(1, 0, 1, 0), (120, 1, 300, 1), (140, 1, 500, 1)], False),
])
def test_system_helper_cannot_exempt_a_job_or_its_children(land, rows, expected):
    assert land._darwin_generation_excluded(100, rows, {120}) is expected


@pytest.mark.parametrize("witness, accepted", [
    ((120, 1), True), ((121, 1), False), ((120, 100), False), (None, False),
])
@pytest.mark.parametrize("marked", [True, False, None])
def test_signed_service_proof_requires_stable_identity(land, monkeypatch, witness, accepted, marked):
    monkeypatch.setattr(land, "_darwin_proc_info", lambda: None)
    monkeypatch.setattr(land, "_darwin_pid_snapshot", lambda: [42])
    identities = iter([(120, 1), witness])
    monkeypatch.setattr(land, "_darwin_process_identity", lambda: (lambda pid: next(identities), None))
    monkeypatch.setattr(land, "_darwin_system_image", lambda pid: "/usr/sbin/distnoted")
    monkeypatch.setattr(land, "_darwin_job_marker", lambda _: lambda pid: marked)
    monkeypatch.setattr(land, "_darwin_signed_system_image", lambda path: True)
    monkeypatch.setattr(land, "_darwin_fenced_census", lambda _: [(1, 0, 1, 0), (120, 1, 300, 1)])
    assert bool(land._darwin_service_proof(100)) is (accepted and marked is False)


@pytest.mark.parametrize("image, signed", [
    ("/usr/sbin/distnoted", False), ("/tmp/distnoted", True), ("/usr/bin/python3", True),
])
def test_service_identity_rejects_unsigned_or_unlisted_images(land, monkeypatch, image, signed):
    monkeypatch.setattr(land, "_darwin_pid_snapshot", lambda: [42])
    monkeypatch.setattr(land, "_darwin_process_identity", lambda: (lambda pid: (120, 1), None))
    monkeypatch.setattr(land, "_darwin_job_marker", lambda _: lambda pid: False)
    monkeypatch.setattr(land, "_darwin_system_image", lambda pid: image)
    monkeypatch.setattr(land, "_darwin_signed_system_image", lambda path: signed)
    assert land._darwin_service_proof(100) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="uses macOS image authentication")
def test_system_image_authentication_uses_the_running_program(land):
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        try:
            assert land._darwin_system_image(child.pid) == "/bin/cat"
            assert land._darwin_signed_system_image("/usr/sbin/distnoted")
        finally:
            child.stdin.close()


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
        return {"method": "fenced-ancestry"} if certified else None

    monkeypatch.setattr(land, '_darwin_ambiguous_orphans', stale_report)
    monkeypatch.setattr(land, '_darwin_job_gone', fresh_census)
    with path.open('a+') as held:
        land._arm_process_hold(held.fileno())
        result = land._guard_command(['/bin/sh', '-c', 'exit 7'], 5, True, held.fileno())
    assert result == (7 if certified else 125)
    assert lookups and lookups[0] > 1
    assert bool(path.read_bytes()) is not certified
    assert bool(list(tmp_path.glob("process-recovery-*.json"))) is certified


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
        return {"method": "fenced-ancestry"} if fresh_census else None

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
