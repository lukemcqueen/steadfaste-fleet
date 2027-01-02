"""Deployment recovery and interruption cases for fleet-land.py."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_fleet_land import Host, SCRIPTS, _pinned_recovery_scripts, _rewriting_push_hook, git


def test_only_live_deployment_merge_defers_the_second_update(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    hook = host.hooks / "post-merge"
    shutil.copy(SCRIPTS.parent / "install/hooks/post-merge", hook)
    hook.chmod(0o755)
    installed = tmp_path / ".steadfaste-fleet/scripts"
    installed.mkdir(parents=True)
    helper = installed / "fleet-land.py"
    helper.symlink_to(host.scripts / "fleet-land.py")
    _pinned_recovery_scripts(host, include_policy=True)
    updater = host.main / "ops/scripts/fleet-update.sh"
    runs = tmp_path / "updates"
    updater.write_text(f'# fleet-pinned-deploy-v1\necho "update $*" >> "{runs}"\n')
    (updater.parent / "fleet-dogfood.sh").write_text(
        'bash "$(dirname "$0")/fleet-update.sh" --pinned-tip="${2#--deploy-tip=}"\n')
    (updater.parent / "manage/verify-landed.py").write_text(
        f"import sys\nwith open({str(runs)!r}, 'a') as log:\n"
        "    print('verify', sys.argv[sys.argv.index('--tip') + 1], file=log)\n")
    host.commit(host.main, "fixture.txt", "instrument pinned deployment\n")
    git(host.main, "push", "origin", "main")
    topic = host.branch("topic")
    tip = git(topic, "rev-parse", "HEAD")
    host.test_receipt(topic)
    host.close(topic)
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    assert runs.read_text().splitlines() == [f"update --pinned-tip={tip}", f"verify {tip}"]
    assert git(host.main, "rev-parse", "HEAD") == tip

    # Exercise the real hook with no token, a stale token and a missing helper.
    with (repo.dir / "run.lock").open("a+") as lock:
        host.land.fcntl.flock(lock, host.land.fcntl.LOCK_EX)
        for mode in ("ordinary", "stale", "missing"):
            if mode != "ordinary":
                monkeypatch.setenv("FLEET_DEPLOYMENT_MERGE", "stale")
            if mode == "missing":
                helper.unlink()
            git(host.main, "merge", "--ff-only", host.commit(topic, mode + ".txt", mode))
        assert runs.read_text().splitlines()[2:] == ["update "] * 3


def test_guarded_fast_forward_will_not_move_an_operator_branch(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    base = git(host.main, "rev-parse", "HEAD")
    topic = host.branch("candidate", file="candidate.txt")
    tip = git(topic, "rev-parse", "HEAD")
    landing = host.land.Landing(host.land.Repo(host.main))
    timed = host.land._timed_command

    def switch_before_guard(command, *args, **kwargs):
        if command[2:4] == ["_move-checkout", str(host.main)] and command[4] == "merge":
            git(host.main, "switch", "-q", "-c", "operator")
        return timed(command, *args, **kwargs)

    with monkeypatch.context() as concurrent:
        concurrent.setattr(host.land, "_timed_command", switch_before_guard)
        with pytest.raises(host.land.Stop, match="guarded checkout changed before fast-forwarding"):
            landing.fast_forward_deployment_checkout({}, tip, {})
    assert git(host.main, "rev-parse", "main") == base == git(host.main, "rev-parse", "operator")
    assert git(host.main, "branch", "--show-current") == "operator"
    git(host.main, "switch", "-q", "main")
    landing.fast_forward_deployment_checkout({}, tip, {})
    assert git(host.main, "rev-parse", "HEAD") == tip
    assert git(host.main, "rev-parse", "operator") == base


@pytest.mark.parametrize("operator_change", ["switch", "commit"])
def test_guard_rechecks_head_and_branch_after_checkout_validation(tmp_path, monkeypatch, operator_change):
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    base = git(host.main, "rev-parse", "HEAD")
    tip = git(host.branch("candidate", file="candidate.txt"), "rev-parse", "HEAD")
    initial_check = host.land.Landing.deployment_checkout_problem
    preserved = base

    def change_during_validation(landing):
        nonlocal preserved
        assert not initial_check(landing)
        if operator_change == "switch":
            git(host.main, "switch", "-q", "-c", "operator")
        else:
            preserved = host.commit(host.main, "operator.txt", "concurrent commit\n")
        return ""

    monkeypatch.setattr(host.land.Landing, "deployment_checkout_problem", change_during_validation)
    monkeypatch.setattr(host.land.os, "execvp", lambda *_a: pytest.fail("Git ran after the checkout changed"))
    assert host.land.main(["_move-checkout", str(host.main), "merge", tip, json.dumps({"head": base})]) == 1
    assert git(host.main, "rev-parse", "HEAD") == git(host.main, "rev-parse", "main") == preserved
    assert git(host.main, "rev-parse", "candidate") == tip


def test_pre_push_uses_the_pinned_candidate_policy_before_running_any_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    scripts = host.main / "ops/scripts/lib"
    for name in ("test-receipt-check.py", "test-select.py", "review-receipt-check.py"):
        shutil.copy(SCRIPTS / "lib" / name, scripts)
    (scripts / "always-review-paths.txt").write_text("candidate-protected.txt\n")
    base = host.commit(host.main, ".gitignore", "__pycache__/\n")
    git(host.main, "push", "-q", "origin", "main")
    host.close(host.branch("protected", file="candidate-protected.txt"))
    host.close(host.branch("other", file="other.txt"))
    real_lib = host.land._lib

    def permissive_worker(name):
        module = real_lib(name)
        if name == "test-receipt-check":
            module.touches_always_review = lambda *_: False
        return module

    monkeypatch.setattr(host.land, "_lib", permissive_worker)
    monkeypatch.setattr(host.land, "_pinned_receipt_lib", host.pinned_receipt_lib)
    hook = host.hooks / "pre-push"
    pushed = tmp_path / "hook-ran"
    hook.write_text(f'#!/bin/bash\ntouch "{pushed}"\n')
    hook.chmod(0o755)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *_: "")
    assert "no review receipt for exact landing range" in " ".join(host.run()["notes"])
    assert git(host.origin, "rev-parse", "main") == base
    assert not pushed.exists()


def test_candidate_push_cannot_skip_protected_changes_since_last_verified_deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host, include_policy=True)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    verified = git(host.origin, "rev-parse", "main")
    host.land.write_json(repo.last, {"deployment": {"base": verified, "tip": verified, "status": "verified"}})
    advanced = host.commit(host.main, "requirements.txt", "protected change already on origin\n")
    git(host.main, "push", "-q", "origin", "main")
    candidate = host.branch("candidate", file="ordinary.txt")
    tip = git(candidate, "rev-parse", "HEAD")
    host.close(candidate)
    hook = host.hooks / "pre-push"
    hook_marker = tmp_path / "deployment-hook"
    hook.write_text(f'#!/bin/bash\ntouch "{hook_marker}"\n')
    hook.chmod(0o755)
    tested = []
    monkeypatch.setattr(host.land.Landing, "tests", lambda _, __, base, full: tested.append((base, full)) or "")
    worker = host.land.Landing(repo)
    records = repo.records()
    candidate_repo = host.land.Repo(candidate)
    assert host.land.Landing(candidate_repo).review_gap(advanced, tip) == verified
    assert host.land.Landing(candidate_repo).review_gap(verified, tip) == ""
    host.land.write_json(repo.last, {"deployment": {"status": "pending", "base": verified, "tip": advanced}})
    with pytest.raises(host.land.Stop, match="deployment recovery is pending"):
        host.land.Landing(candidate_repo).review_gap(advanced, tip)
    host.land.write_json(repo.last, {"deployment": {"base": verified, "tip": advanced, "status": "verified"}})
    assert host.land.Landing(candidate_repo).review_gap(advanced, tip) == ""
    host.land.write_json(repo.last, {"deployment": {"base": verified, "tip": verified, "status": "verified"}})
    with pytest.raises(host.land.Stop, match=f"{verified}\\.\\.{tip}"):
        worker.attempt(records)
    assert git(host.origin, "rev-parse", "main") == advanced and not hook_marker.exists()
    receipt = host.state / f".reviewed-{repo.slug}-{tip}.json"
    evidence = json.dumps({
        "verdict": "CLEAN", "tip_sha": tip, "base_sha": verified,
        "reviewed_blobs": host.rrc.range_blobs(candidate, verified, tip),
    })
    receipt.write_text(evidence)
    with monkeypatch.context() as removed:
        def lose_review(_landing, _tree, base, full):
            assert base == verified and full
            receipt.unlink()
            return ""

        removed.setattr(host.land.Landing, "tests", lose_review)
        with pytest.raises(host.land.Stop, match="review coverage changed while testing"):
            worker.attempt(records)
    assert not hook_marker.exists()
    receipt.write_text(evidence)
    host.test_receipt(candidate)
    assert worker.attempt(records) and tested == [(verified, True)]
    assert hook_marker.exists() and git(host.origin, "rev-parse", "main") == tip


def test_deployment_cannot_use_test_receipt_that_omits_an_earlier_range(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    first = git(host.main, "rev-parse", "HEAD")
    newer = host.commit(host.main, "earlier.txt", "not covered by the newer receipt\n")
    tip = host.commit(host.main, "next.txt", "covered by the newer receipt\n")
    git(host.main, "push", "-q", "origin", "main")
    host.land.write_json(repo.pending_deployment, {"base": newer, "verify_base": first, "tip": tip,
                                                  "status": "pending", "earlier_receipt_pending": True})
    scans = []
    actual = host.land._lib

    def library(name):
        module = actual(name)
        if name == "test-receipt-check":
            def scan(_state, _slug, _source, base, end, need_full):
                scans.append((base, end, need_full))
                return (tmp_path / "narrow-receipt", "") if base == newer else (None, "earlier tests missing")
            module.scan = scan
        return module

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", lambda *_a, **_k: pytest.fail("narrow receipt admitted"))
    assert "earlier tests missing" in " ".join(host.run()["notes"])
    assert scans == [(first, tip, True)]


def test_ordinary_external_advance_requires_full_tests_before_any_push_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    (host.main / ".github/workflows").mkdir(parents=True)
    host.commit(host.main, ".github/workflows/ci-self-hosted.yml", "on: push\n")
    git(host.main, "push", "-q", "origin", "main")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    verified = git(host.origin, "rev-parse", "main")
    host.land.write_json(repo.last, {"deployment": {"base": verified, "tip": verified, "status": "verified"}})
    advanced = host.commit(host.main, "external.txt", "ordinary unverified change\n")
    git(host.main, "push", "-q", "origin", "main")
    candidate = host.branch("candidate", file="ordinary.txt")
    tip = git(candidate, "rev-parse", "HEAD")
    host.close(candidate)
    hook_marker = tmp_path / "deployment-hook"
    hook = host.hooks / "pre-push"
    hook.write_text(f'#!/bin/bash\ntouch "{hook_marker}"\n')
    hook.chmod(0o755)
    full_available = False
    runner_status = 2
    scanned = []
    actual_lib, actual_run = host.land._lib, host.land._timed_command

    def library(name):
        module = actual_lib(name)
        if name == "test-receipt-check":
            def scan(_state, _slug, _source, base, _end, need_full):
                scanned.append((base, need_full))
                return (tmp_path / "test-receipt", "") if full_available or not need_full else (None, "targeted only")
            module.scan = scan
        return module

    def timed(command, *args, **kwargs):
        if command[0] == "bash" and command[1].endswith("fleet-test.sh"):
            assert command[2:] == ["--full", "--alone", "--base", verified]
            return subprocess.CompletedProcess(command, runner_status)
        return actual_run(command, *args, **kwargs)

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "_timed_command", timed)
    worker = host.land.Landing(repo)
    records = repo.records()
    with pytest.raises(host.land.Stop, match="the tests gave no answer"):
        worker.attempt(records)
    assert not hook_marker.exists() and git(host.origin, "rev-parse", "main") == advanced
    runner_status = 0
    with pytest.raises(host.land.Stop, match="without a receipt for the required landing range"):
        worker.attempt(records)
    assert not hook_marker.exists() and git(host.origin, "rev-parse", "main") == advanced
    full_available = True
    scanned.clear()
    assert worker.attempt(records)
    assert hook_marker.exists() and git(host.origin, "rev-parse", "main") == tip
    # Reuse the full receipt, then independently recheck it at promotion admission.
    assert scanned == [(verified, True), (verified, True)]


@pytest.mark.parametrize("external", [True, False])
def test_always_review_requires_an_exact_combined_receipt_before_push_and_deployment(tmp_path, monkeypatch, external):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    base = git(host.main, "rev-parse", "HEAD")
    first = host.branch("first", file="requirements.txt")
    second = host.branch("second", file="other.txt")
    host.close(first)
    host.close(second)
    ran = []
    real_lib = host.land._lib

    def library(name):
        module = real_lib(name)
        if name == "test-receipt-check":
            module.scan = lambda *_a: (tmp_path / "full-test-receipt", "")
        return module

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *_a: "")
    monkeypatch.setattr(host.land, "deployment_command", lambda command, *_a, **_k: ran.append(command) or 0)
    assert "no review receipt for exact landing range" in " ".join(host.run()["notes"])
    assert git(host.origin, "rev-parse", "main") == base and ran == []

    pending_review = host.land.read_json(repo.pending_combined_review)
    tip = pending_review["tip"]
    assert pending_review["base"] == base
    assert git(host.main, "rev-parse", host.land.COMBINED_REVIEW_REF) == tip
    assert host.rrc.scan_covering(host.state, repo.slug, tip, base, host.main)[0]
    if external:
        # An externally accepted push can have recursive coverage from its two parents only.
        git(host.main, "push", "-q", "origin", f"{tip}:main")
        host.land.write_json(repo.pending_deployment, {"base": base, "tip": tip, "status": "pending"})
        pending = host.run()
        assert pending["deployment"]["status"] == "pending"
        assert "no review receipt for exact range" in " ".join(pending["notes"]) and ran == []
    else:
        # A fresh worker must reuse the existing commit even before the review arrives.
        monkeypatch.setattr(host.land.Landing, "merge", lambda *_a: pytest.fail("regenerated held merge"))
        assert "no review receipt for exact landing range" in " ".join(host.run()["notes"])
        assert host.land.read_json(repo.pending_combined_review) == pending_review
    (host.state / f".reviewed-{repo.slug}-{tip}.json").write_text(json.dumps({
        "verdict": "CLEAN", "tip_sha": tip, "base_sha": base,
        "reviewed_blobs": host.rrc.range_blobs(host.main, base, tip),
    }))
    if not external:
        combined = host.tmp / "combined"
        git(host.main, "worktree", "add", "-q", "-b", "combined", str(combined), tip)
        host.close(combined)
    assert host.run()["deployment"]["status"] == "verified" and ran
    assert git(host.origin, "rev-parse", "main") == tip
    assert not repo.pending_combined_review.exists()


def _passing_promotion_tests(host, monkeypatch):
    """Stub test execution but write actual evidence for the exact candidate tree."""
    def tests(_landing, tree, _base, _require_full=False):
        host.test_receipt(tree)
        return ""

    monkeypatch.setattr(host.land.Landing, "tests", tests)


@pytest.mark.parametrize("external_advance", [True, False])
def test_later_push_resolves_the_earlier_pending_deployment(tmp_path, monkeypatch, external_advance):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    _passing_promotion_tests(host, monkeypatch)
    monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 7)
    repo = host.land.Repo(host.main)

    first = host.branch("first", 1)
    host.close(first)
    live_map, old_map, new_map = _rewriting_push_hook(host, monkeypatch)
    first_landing = host.land.Landing(repo)
    assert first_landing.attempt(repo.records())
    first_tip = git(first, "rev-parse", "HEAD")
    first_path = repo.dir / f"deployment-{first_tip}.json"
    assert json.loads(first_path.read_text())["status"] == "pending"
    [snapshot] = map(Path, first_landing.result["deployment"]["previous_manifests"])
    assert snapshot.read_text() == old_map
    assert live_map.read_text() == new_map

    if external_advance:
        git(host.main, "merge", "--ff-only", "origin/main")
        external_tip = host.commit(host.main, "outside-queue.txt", "external advance\n")
        git(host.main, "push", "-q", "origin", "main")
        external = host.run()["deployment"]
        assert external["status"] == "pending" and external["tip"] == external_tip
        assert external["external_successor"] and external["verify_base"] == first_landing.result["deployment"]["base"]
        assert host.land.sweep() == 0 and host.started[-1] == ("--if-idle",)
        abandoned = host.branch("abandoned", file="abandoned.txt", reviewed=False)
        abandoned_tip = git(abandoned, "rev-parse", "HEAD")
        host.land.write_json(repo.in_flight, {"repo": str(host.main), "base": first_tip,
                                              "tip": abandoned_tip,
                                              "previous_manifest": first_landing.snapshot_deploy_manifest(abandoned_tip)})
        empty = host.run()
        assert "did not reach main" in " ".join(empty["notes"])
        assert empty["deployment"]["tip"] == external_tip
        assert json.loads(repo.pending_deployment.read_text())["status"] == "pending"

    second = host.branch("second", 2)
    host.close(second)
    assert host.land.Landing(repo).attempt(repo.records())
    second_tip = git(second, "rev-parse", "HEAD")
    first_result = json.loads(first_path.read_text())
    assert first_result["status"] == "superseded"
    if not external_advance:
        assert first_result["superseded_by"] == second_tip
    second_result = json.loads((repo.dir / f"deployment-{second_tip}.json").read_text())
    assert second_result["status"] == "pending" and second_result["verify_base"] == first_result["base"]
    assert second_result["base"] == (first_result["base"] if external_advance else git(second, "rev-parse", "HEAD^"))
    assert bool(second_result.get("external_successor")) is external_advance
    earliest, *intermediate = map(Path, second_result["previous_manifests"])
    assert earliest == snapshot and earliest.read_text() == old_map
    assert len(intermediate) == (3 if external_advance else 1)
    assert all(path != earliest and path.read_text() == new_map for path in intermediate)


@pytest.mark.parametrize("interrupted", [False, True])
def test_unconfirmed_fleet_push_requires_a_reviewed_reclose_after_restoration(tmp_path, monkeypatch, interrupted):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    topic = host.branch("needs-reclose", 2)
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    live_map, original, hook_map = _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    with hook.open("a") as stream:
        stream.write("sleep 60\n")
    normal = host.land.git

    def interrupted_after_hook(tree, *args, **kwargs):
        result = normal(tree, *args, **kwargs)
        if args[0] == "push":
            assert result.returncode == 124 and live_map.read_text() == hook_map
            raise KeyboardInterrupt()
        return result

    def deployed(command, *args, **guard):
        if command[0] == "env":
            live_map.write_text(original)
        return 0

    _passing_promotion_tests(host, monkeypatch)
    monkeypatch.setattr(host.land, "deployment_command", deployed)
    with monkeypatch.context() as timed:
        timed.setitem(host.land.GIT_LIMIT_S, "push", 1)
        if interrupted:
            timed.setattr(host.land, "git", interrupted_after_hook)
            with pytest.raises(KeyboardInterrupt):
                host.run()
            assert repo.in_flight.exists()
        else:
            assert host.run()["deployment"]["status"] == "verified"
    hook.unlink()
    result = host.run()
    assert result["deployment"]["status"] == "verified" and live_map.read_text() == original
    assert tip in result["failed"] and "close again" in result["failed"][tip]
    assert not repo.in_flight.exists() and not repo.unresolved_maps.exists()
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    assert not host.on_main(topic)
    host.close(topic)
    assert host.run()["landed"] == ["needs-reclose"]
    assert host.on_main(topic)


def test_acknowledged_fleet_push_rewound_before_refresh_retains_restoration_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("rewound", 2)
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    deployed, old_map, changed_map = _rewriting_push_hook(host, monkeypatch)
    normal = host.land.git

    def rewind_after_ack(path, *args, **kwargs):
        result = normal(path, *args, **kwargs)
        if args[0] == "push":
            assert result.returncode == 0 and deployed.read_text() == changed_map
            git(host.origin, "update-ref", "refs/heads/main", base, tip)
        return result

    def deployment(argv, *args, **kwargs):
        if argv[0] == "env":
            deployed.write_text(old_map)
        return 0

    _passing_promotion_tests(host, monkeypatch)
    monkeypatch.setattr(host.land, "deployment_command", deployment)
    with monkeypatch.context() as during_push:
        during_push.setattr(host.land, "git", rewind_after_ack)
        assert not host.run()["landed"]
    assert host.land.read_json(repo.in_flight)["accepted"]
    assert not repo.pending_deployment.exists()
    restored = host.run()
    assert restored["deployment"]["status"] == "verified"
    assert deployed.read_text() == old_map
    assert tip in restored["failed"] and not host.on_main(topic)
    assert not repo.in_flight.exists() and not repo.unresolved_maps.exists()
    assert not host.run()["landed"]
    host.close(topic)
    assert host.run()["landed"] == ["rewound"]


def test_ordinary_acknowledged_push_persists_its_floor_before_rewind_hold(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("rewound", 2)
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    normal = host.land.git

    def rewind_after_ack(path, *args, **kwargs):
        result = normal(path, *args, **kwargs)
        if args[:2] == ("push", "origin"):
            assert result.returncode == 0
            git(host.origin, "update-ref", "refs/heads/main", base, tip)
        return result

    def interrupt_hold(*args, **kwargs):
        raise KeyboardInterrupt()

    with monkeypatch.context() as during_push:
        during_push.setattr(host.land, "git", rewind_after_ack)
        during_push.setattr(host.land.Landing, "hold_rewound_candidates", interrupt_hold)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    assert host.land.read_json(repo.in_flight)["accepted"]
    assert host.land.read_json(repo.last)["main_floor"]["tip"] == tip
    result = host.run()
    assert "rewound or diverged" in result["failed"][tip]
    assert not host.on_main(topic) and not repo.in_flight.exists()
    host.close(topic)
    assert host.run()["landed"] == ["rewound"]


def test_fleet_recovers_when_an_acknowledged_push_rewinds_after_journal_removal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("accepted", 2)
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    live, old_map, changed_map = _rewriting_push_hook(host, monkeypatch)
    _passing_promotion_tests(host, monkeypatch)

    def interrupt(landing):
        assert not repo.in_flight.exists()
        assert landing.result["deployment"]["accepted_push"]["tip"] == tip
        raise KeyboardInterrupt()

    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "deploy", interrupt)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    accepted = host.land.read_json(repo.pending_deployment)["accepted_push"]
    assert accepted["tip"] == tip and live.read_text() == changed_map
    dependent = host.branch("dependent", file="dependent.txt")
    dependent_tip = git(dependent, "rev-parse", "HEAD")
    host.close(dependent)
    git(host.origin, "update-ref", "refs/heads/main", base, tip)

    def deployment(argv, *args, **kwargs):
        if argv[0] == "env":
            live.write_text(old_map)
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deployment)
    held = host.run()
    assert held["deployment"]["status"] == "rewound"
    assert repo.in_flight.is_file()
    assert "rewound or diverged" in held["failed"][dependent_tip]
    restored = host.run()
    assert restored["deployment"]["status"] == "verified"
    assert restored["deployment"]["rollback_manifest"] == accepted["previous_manifest"]
    assert live.read_text() == old_map and not repo.in_flight.exists()
    assert dependent_tip in restored["failed"] and not host.on_main(dependent)


def test_fleet_rechecks_checkout_branch_after_receipt_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    candidate = host.branch("candidate", file="candidate.txt")
    host.close(candidate)
    _passing_promotion_tests(host, monkeypatch)
    admit = host.land.Landing.admit_deployment

    def admit_then_switch(landing, *args, **kwargs):
        accepted = admit(landing, *args, **kwargs)
        assert accepted
        git(host.main, "switch", "-q", "-c", "operator")
        return accepted

    monkeypatch.setattr(host.land.Landing, "admit_deployment", admit_then_switch)
    monkeypatch.setattr(host.land, "deployment_command", lambda *_a, **_kw: pytest.fail("wrong checkout deployed"))
    result = host.run()
    assert result["deployment"]["status"] == "pending"
    assert "it is not on main" in " ".join(result["notes"])
    assert git(host.main, "rev-parse", "main") == base == git(host.main, "rev-parse", "operator")


def test_fleet_does_not_dispatch_after_remote_rewinds_during_normal_deployment_preparation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("accepted", file="accepted.txt")
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    _passing_promotion_tests(host, monkeypatch)
    snapshot = host.land.Landing.snapshot_expected_manifest

    def snapshot_and_rewind(landing, updater, path, expected_tip):
        expected = snapshot(landing, updater, path, expected_tip)
        assert expected_tip == tip
        git(host.origin, "update-ref", "refs/heads/main", base, tip)
        return expected

    monkeypatch.setattr(host.land.Landing, "snapshot_expected_manifest", snapshot_and_rewind)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *args, **kwargs: pytest.fail("deployment dispatched on a stale remote tip"))
    result = host.run()
    assert "rewound or diverged" in " ".join(result["notes"])
    assert result["deployment"]["status"] == "rewound"
    move = result["deployment"]["accepted_push"]["checkout_update"]
    assert move["before"] == base and move["tip"] == tip
    assert host.land.Landing(host.land.Repo(host.main)).owns_checkout_update(move, tip)


@pytest.mark.parametrize(("unpublished_local", "advance", "reset_failure"), [
    (False, False, None), (True, False, None), (False, True, None), (False, True, "interrupt"),
    (False, True, "rewind"), (False, False, "dirty"), (False, False, "branch switch"),
    (False, False, "guard branch switch"),
])
def test_fleet_rewind_restores_an_owned_checkout_after_interrupted_verification(
    tmp_path, monkeypatch, unpublished_local, advance, reset_failure
):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    before = host.commit(host.main, "local.txt", "preserve local history\n") if unpublished_local else base
    topic = host.branch("accepted", file="accepted.txt")
    if unpublished_local:
        git(topic, "merge", "--no-ff", "-m", "include permanent checkout", before)
        host.receipt(topic, git(topic, "rev-parse", "HEAD"))
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    live, old_map, changed_map = _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    _passing_promotion_tests(host, monkeypatch)

    def interrupted(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            assert git(host.main, "rev-parse", "HEAD") == tip
            raise KeyboardInterrupt()
        return 0

    with monkeypatch.context() as transient:
        transient.setattr(host.land, "deployment_command", interrupted)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    pending = host.land.read_json(repo.pending_deployment)
    move = pending["accepted_push"]["checkout_update"]
    assert move["before"] == before and move["tip"] == tip
    assert host.land.Landing(repo).owns_checkout_update(move, tip)
    assert live.read_text() == changed_map
    git(host.origin, "update-ref", "refs/heads/main", base, tip)

    make_dirty = reset_failure == "dirty"
    local_file = host.main / "operator.txt"

    def deployment(argv, *args, **kwargs):
        if argv[0] == "env":
            live.write_text(old_map)
        if argv[0] == sys.executable and make_dirty:
            local_file.write_text("concurrent work\n")
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deployment)
    if reset_failure == "branch switch":
        stage = host.land.Landing.stage_checkout_move

        def stage_and_switch(landing, *args):
            action = stage(landing, *args)
            git(host.main, "switch", "-q", "-c", "operator")
            return action

        with monkeypatch.context() as switched:
            switched.setattr(host.land.Landing, "stage_checkout_move", stage_and_switch)
            held = host.run()
            if git(host.main, "branch", "--show-current") == "main":
                held = host.run()
        assert "changed before restoration could reset it" in " ".join(held["notes"])
        assert held["deployment"]["status"] == "pending"
        assert git(host.main, "rev-parse", "main") == tip == git(host.main, "rev-parse", "operator")
        git(host.main, "switch", "-q", "main")
    if reset_failure == "guard branch switch":
        timed = host.land._timed_command

        def switch_before_guard(command, *args, **kwargs):
            if command[2:4] == ["_move-checkout", str(host.main)] and command[4] == "reset":
                git(host.main, "switch", "-q", "-c", "operator")
            return timed(command, *args, **kwargs)

        with monkeypatch.context() as switched:
            switched.setattr(host.land, "_timed_command", switch_before_guard)
            held = host.run()
            if git(host.main, "branch", "--show-current") == "main":
                held = host.run()
        assert "guarded checkout changed before restoration could reset it" in " ".join(held["notes"])
        assert held["deployment"]["status"] == "pending"
        assert git(host.main, "rev-parse", "main") == tip == git(host.main, "rev-parse", "operator")
        git(host.main, "switch", "-q", "main")
    host.run()
    if make_dirty:
        if not local_file.exists():
            host.run()
        pending = host.land.read_json(repo.pending_deployment)
        assert pending["status"] == "pending" and pending["checkout_update"] == move
        assert "cannot be safely reconciled" in " ".join(host.land.read_json(repo.last)["notes"])
        assert local_file.read_text() == "concurrent work\n"
        local_file.unlink()
        make_dirty = False
    if advance:
        external = host.branch("external", file="external.txt", reviewed=False)
        latest = git(external, "rev-parse", "HEAD")
        normal_deploy, library = host.land.Landing.deploy, host.land._lib

        def receipt_library(name):
            lib = library(name)
            if name == "test-receipt-check":
                lib.scan = lambda *_: (tmp_path / "tested-external-receipt", "")
            return lib

        def deploy_after_advance(landing):
            assert landing.result["deployment"]["checkout_update"] == move
            git(external, "push", "-q", "origin", "HEAD:main")
            return normal_deploy(landing)

        def reset_with_failure(path, *args, **kwargs):
            result = real_git(path, *args, **kwargs)
            if args == ("reset", "--keep", latest) and result.returncode == 0:
                if reset_failure == "interrupt":
                    raise KeyboardInterrupt()
                git(host.origin, "update-ref", "refs/heads/main", base, latest)
            return result

        real_git = host.land.git
        with monkeypatch.context() as drift:
            drift.setattr(host.land, "_lib", receipt_library)
            drift.setattr(host.land.Landing, "deploy", deploy_after_advance)
            if reset_failure:
                drift.setattr(host.land, "git", reset_with_failure)
            if reset_failure == "interrupt":
                with pytest.raises(KeyboardInterrupt):
                    host.run()
            else:
                restored = host.run()
        assert git(host.main, "rev-parse", "HEAD") == latest
        if reset_failure:
            persisted = host.land.read_json(repo.pending_deployment)
            move = persisted["checkout_update"]
            assert move["before"] == before
            assert host.land.Landing(repo).owns_checkout_update(move, latest)
            if reset_failure == "interrupt":
                git(host.origin, "update-ref", "refs/heads/main", base, latest)
            else:
                assert restored["deployment"]["status"] != "verified" and repo.unresolved_maps.is_file()
            monkeypatch.setattr(host.land, "_lib", receipt_library)
            restored = host.run()
            if restored["deployment"]["status"] != "verified":
                restored = host.run()
            assert git(host.main, "rev-parse", "HEAD") == before
        assert restored["deployment"]["status"] == "verified" and live.read_text() == old_map
        return
    restored = host.run()
    assert restored["deployment"]["status"] == "verified" and live.read_text() == old_map
    assert git(host.main, "rev-parse", "HEAD") == before
    if unpublished_local:
        assert (host.main / "local.txt").read_text() == "preserve local history\n"
        return
    hook.unlink()
    successor = host.branch("successor", file="successor.txt")
    host.close(successor)
    landed = host.run()
    assert landed["landed"] == ["successor"] and landed["deployment"]["status"] == "verified"
    assert git(host.main, "rev-parse", "HEAD") == git(successor, "rev-parse", "HEAD")


def test_fleet_rewind_of_an_accepted_push_requires_the_earlier_external_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    verified = git(host.origin, "rev-parse", "main")
    rollback = host.commit(host.main, "external.txt", "earlier unverified external change\n")
    git(host.main, "push", "-q", "origin", "main")
    host.land.write_json(repo.pending_deployment, {"status": "verified", "base": verified, "tip": verified})
    candidate = host.branch("accepted", file="candidate.txt")
    tip = git(candidate, "rev-parse", "HEAD")
    host.close(candidate)
    _passing_promotion_tests(host, monkeypatch)
    with monkeypatch.context() as interrupted:
        def stop_before_deploy(_landing):
            raise KeyboardInterrupt()

        interrupted.setattr(host.land.Landing, "deploy", stop_before_deploy)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    pending = host.land.read_json(repo.pending_deployment)
    assert pending["tip"] == tip and pending["base"] == verified
    assert pending["earlier_receipt_pending"] and "restore_base" not in pending
    git(host.origin, "update-ref", "refs/heads/main", rollback, tip)
    assert host.run()["deployment"]["status"] == "rewound"
    accepted_tests = False
    library = host.land._lib

    def receipt_library(name):
        lib = library(name)
        if name == "test-receipt-check":
            lib.touches_always_review = lambda *_: True

            def scan(_state, _slug, _source, base, end, need_full):
                assert (base, end, need_full) == (verified, rollback, True)
                return (tmp_path / "exact-tests" if accepted_tests else None), "test fixture"

            lib.scan = scan
        return lib

    monkeypatch.setattr(host.land, "_lib", receipt_library)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *args, **kwargs: pytest.fail("restoration was dispatched without coverage"))
    assert "no test receipt" in " ".join(host.run()["notes"])
    accepted_tests = True
    assert "no review receipt" in " ".join(host.run()["notes"])
    (host.state / f".reviewed-{repo.slug}-{rollback}.json").write_text(json.dumps({
        "verdict": "CLEAN", "tip_sha": rollback, "base_sha": verified,
        "reviewed_blobs": host.rrc.range_blobs(host.main, verified, rollback),
    }))
    monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 0)
    assert host.run()["deployment"]["status"] == "verified"


@pytest.mark.parametrize("earlier_gap", [False, True])
def test_fleet_recovers_owned_checkout_when_a_successor_rewinds_to_the_accepted_tip(tmp_path, monkeypatch, earlier_gap):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    verified = git(host.origin, "rev-parse", "main")
    if earlier_gap:
        host.commit(host.main, "earlier.txt", "earlier external advance\n")
        git(host.main, "push", "-q", "origin", "main")
        host.land.write_json(repo.pending_deployment, {"status": "verified", "base": verified, "tip": verified})
    accepted = host.branch("accepted", file="accepted.txt")
    accepted_tip = git(accepted, "rev-parse", "HEAD")
    external = host.tmp / "wt-external"
    git(host.main, "worktree", "add", "-q", "-b", "external", str(external), accepted_tip)
    successor = host.commit(external, "external.txt", "external advance\n")
    host.close(accepted)
    receipts_allowed = True
    real_deploy, library = host.land.Landing.deploy, host.land._lib

    def receipt_library(name):
        lib = library(name)
        if name == "test-receipt-check":
            if earlier_gap:
                lib.touches_always_review = lambda *_: True

            def scan(_state, _slug, _source, base, tip, need_full):
                if earlier_gap:
                    assert (base, need_full) == (verified, True)
                return (tmp_path / "covered-test-receipt" if receipts_allowed else None), "test fixture"

            lib.scan = scan
        return lib

    def review_receipt(tree, tip):
        path = host.state / f".reviewed-{repo.slug}-{tip}.json"
        path.write_text(json.dumps({
            "verdict": "CLEAN", "tip_sha": tip, "base_sha": verified,
            "reviewed_blobs": host.rrc.range_blobs(tree, verified, tip),
        }))
        return path

    if earlier_gap:
        accepted_review = review_receipt(accepted, accepted_tip)
        successor_review = review_receipt(external, successor)

    def deploy_after_advance(landing):
        git(external, "push", "-q", "origin", "HEAD:main")
        return real_deploy(landing)

    def interrupt_verifier(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            assert git(host.main, "rev-parse", "HEAD") == successor
            raise KeyboardInterrupt()
        return 0

    monkeypatch.setattr(host.land, "_lib", receipt_library)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: "")
    with monkeypatch.context() as first:
        first.setattr(host.land.Landing, "deploy", deploy_after_advance)
        first.setattr(host.land, "deployment_command", interrupt_verifier)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    pending = host.land.read_json(repo.pending_deployment)
    assert pending["tip"] == successor
    assert pending["accepted_push"]["tip"] == accepted_tip
    assert pending["accepted_push"]["checkout_update"]["tip"] == successor
    git(host.origin, "update-ref", "refs/heads/main", accepted_tip, successor)
    assert host.run()["deployment"]["status"] == "rewound"
    if earlier_gap:
        accepted_review.unlink()
        successor_review.unlink()
        receipts_allowed = False
        with monkeypatch.context() as held:
            held.setattr(host.land, "deployment_command",
                         lambda *a, **k: pytest.fail("rewound successor has no earlier coverage"))
            waiting = host.run()
            assert waiting["deployment"]["base"] == verified
            assert "no test receipt" in " ".join(waiting["notes"])
            receipts_allowed = True
            assert "no review receipt" in " ".join(host.run()["notes"])
        review_receipt(host.main, accepted_tip)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    assert git(host.main, "rev-parse", "HEAD") == accepted_tip
    assert not repo.in_flight.exists() and not repo.pending_deployment.exists()


def test_fleet_retains_confirmed_checkout_move_until_successor_fast_forward_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("accepted", file="accepted.txt")
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    _passing_promotion_tests(host, monkeypatch)

    def interrupt_verifier(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            raise KeyboardInterrupt()
        return 0

    with monkeypatch.context() as first:
        first.setattr(host.land, "deployment_command", interrupt_verifier)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    assert git(host.main, "rev-parse", "HEAD") == tip
    external = host.branch("external", file="external.txt", reviewed=False)
    new_tip = git(external, "rev-parse", "HEAD")
    git(external, "push", "-q", "origin", "HEAD:main")
    normal_git, real_lib = host.land.git, host.land._lib

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            lib.scan = lambda *_: (tmp_path / "successor-test-receipt", "")
        return lib

    def interrupt_merge(path, *args, **kwargs):
        if args == ("merge", "--ff-only", new_tip):
            move = host.land.read_json(repo.pending_deployment)["accepted_push"]
            assert move["checkout_update"]["tip"] == new_tip
            assert move["previous_checkout_update"]["tip"] == tip
            raise KeyboardInterrupt()
        return normal_git(path, *args, **kwargs)

    monkeypatch.setattr(host.land, "_lib", library)
    with monkeypatch.context() as second:
        second.setattr(host.land, "git", interrupt_merge)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    assert git(host.main, "rev-parse", "HEAD") == tip
    git(host.origin, "update-ref", "refs/heads/main", base, new_tip)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    assert host.run()["deployment"]["status"] == "rewound"
    assert host.run()["deployment"]["status"] == "verified"
    assert git(host.main, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("interrupted", [False, True])
def test_unconfirmed_combined_fleet_push_holds_a_dependent_of_one_topic(tmp_path, monkeypatch, interrupted):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    first, second = host.branch("first", 1), host.branch("second", 10)
    first_tip = git(first, "rev-parse", "HEAD")
    host.close(first)
    host.close(second)
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), first_tip)
    dependent_tip = host.commit(dependent, "dependent.txt", "depends on one constituent of the merge\n")
    host.receipt(dependent, dependent_tip)
    real_git = host.land.git

    def lose_reply(path, *args, **kwargs):
        result = real_git(path, *args, **kwargs)
        if args[0] != "push":
            return result
        combined = git(host.origin, "rev-parse", "main")
        assert result.returncode == 0 and combined != first_tip
        assert host.land.is_ancestor(host.main, first_tip, combined)
        assert not host.land.is_ancestor(host.main, combined, dependent_tip)
        host.close(dependent)
        git(host.origin, "update-ref", "refs/heads/main", base, combined)
        if interrupted:
            raise KeyboardInterrupt()
        return subprocess.CompletedProcess(args, 128, "", "fixture lost the push response")

    _passing_promotion_tests(host, monkeypatch)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    with monkeypatch.context() as transient:
        transient.setattr(host.land, "git", lose_reply)
        if interrupted:
            with pytest.raises(KeyboardInterrupt):
                host.run()
        else:
            host.run()
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    assert "close again" in result["failed"][dependent_tip]
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    assert not host.on_main(dependent) and git(host.origin, "rev-parse", "main") == base


def test_candidate_commands_keep_the_pinned_supervisor_after_live_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    first, conflicting = host.branch("first", 2), host.branch("conflicting", 2)
    host.close(first)
    host.close(conflicting)
    original_fetch, timed = host.land.Landing.fetch, host.land._timed_command
    live = host.scripts / "fleet-land.py"
    checked = []
    replaced = False

    def fetch(landing, **kwargs):
        nonlocal replaced
        tip = original_fetch(landing, **kwargs)
        if not replaced:
            assert landing.recovery_guard["guard_script"].is_file()
            live.write_text("raise SystemExit(91)\n")
            replaced = True
        return tip

    def timed_command(command, limit, lock_fd, **options):
        if replaced:
            guard = options["guard_script"]
            assert guard != live and "def _guard_command(" in guard.read_text()
            checked.append((command[0], *command[3:5]) if command[0] == "git" else tuple(command[:2]))
        result = timed(command, limit, lock_fd, **options)
        if command[:2] == ["bash", str(host.scripts / "fleet-test.sh")] and result.returncode == 0:
            host.test_receipt(options["cwd"])
        return result

    monkeypatch.setattr(host.land.Landing, "fetch", fetch)
    monkeypatch.setattr(host.land, "_timed_command", timed_command)
    monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 0)
    result = host.run()
    assert result["landed"] == ["first"] and "conflicts" in result["left_out"]["conflicting"]
    assert ("git", "worktree", "add") in checked
    assert ("git", "merge", "-m") in checked and ("git", "merge", "--abort") in checked
    assert ("bash", str(host.scripts / "fleet-test.sh")) in checked


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_rejected_push_keeps_its_snapshot_for_a_different_tip(tmp_path, monkeypatch, interrupted):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    _passing_promotion_tests(host, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    first = host.branch("first", 1)
    host.close(first)
    live_map, old_map, new_map = _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    with hook.open("a") as f:
        f.write("exit 1\n")
    real_git = host.land.git
    can_restore = False
    monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 0 if can_restore else 7)

    def interrupt_rejected_push(repo_path, *args, **kwargs):
        result = real_git(repo_path, *args, **kwargs)
        if args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            assert result.returncode != 0
            raise SystemExit("worker died after the rejected push")
        return result

    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(host.land, "git", interrupt_rejected_push)
            with pytest.raises(SystemExit, match="worker died"):
                host.run()
        assert repo.in_flight.is_file()
    else:
        assert "push was refused" in " ".join(host.run()["notes"])
        assert repo.unresolved_maps.is_file()
    assert live_map.read_text() == new_map and not host.on_main(first)
    host.close(first, hold="rejected topic")
    hook.unlink()

    second = host.branch("second", 2)
    host.close(second)
    can_restore = True
    restored = host.run()["deployment"]
    assert restored["status"] == "verified" and not host.on_main(second)
    assert [Path(path).read_text() for path in restored["previous_manifests"]] == [old_map, new_map]
    host.run()
    assert host.on_main(second) and not repo.unresolved_maps.exists() and not repo.in_flight.exists()


@pytest.mark.parametrize("earlier_status", [None, "pending", "verified", "verified-successor"])
def test_pinned_recovery_holds_the_next_push_until_receipts_and_verification_pass(tmp_path, monkeypatch, earlier_status):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    base = git(host.main, "rev-parse", "HEAD")
    rollback_base = base
    if earlier_status in ("pending", "verified"):
        rollback_base = host.commit(host.main, "earlier.txt", "a previous deployment still needs verification\n")
        git(host.main, "push", "-q", "origin", "main")
    _passing_promotion_tests(host, monkeypatch)
    rejected = host.branch("rejected", file="rejected.txt")
    host.close(rejected)
    _, old_map, post_hook_map = _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    with hook.open("a") as stream:
        stream.write("exit 1\n")
    with pytest.raises(host.land.Stop, match="the push was refused"):
        host.land.Landing(repo).attempt(repo.records())
    assert repo.unresolved_maps.is_file() and not repo.pending_deployment.exists()
    hook.unlink()
    host.close(rejected, hold="rejected topic")

    if earlier_status in ("pending", "verified"):
        host.land.write_json(repo.pending_deployment, {"status": earlier_status, "base": base, "tip": rollback_base})
    intermediate = None
    if earlier_status == "verified-successor":
        intermediate = host.commit(host.main, "intermediate.py", "VALUE = 1\n")
    external = host.commit(host.main, "external.py", "VALUE = 2\n")
    git(host.main, "push", "origin", "main")
    if intermediate:
        host.land.write_json(repo.pending_deployment, {"status": "verified", "base": intermediate, "tip": external})
    queued = host.branch("queued", file="queued.py")
    host.close(queued)

    coverage_base = rollback_base if earlier_status == "verified" else base
    test_ranges, commands = [], []
    full_range_tested = False
    real_lib = host.land._lib

    def library(name):
        mod = real_lib(name)
        if name == "test-receipt-check":
            def scan(_state, _slug, _repo, start, end, need_full):
                test_ranges.append((start, end))
                assert need_full
                if start == external or full_range_tested:
                    return tmp_path / "test-receipt", ""
                return None, "external advance is untested"

            mod.scan = scan
            mod.touches_always_review = lambda *_: True
        return mod

    def deploy_command(command, *_, **_guard):
        commands.append(command)
        return 0

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", deploy_command)
    waiting = host.run()["deployment"]
    assert not host.on_main(queued) and waiting["status"] == "pending"
    assert waiting["carried_rejection"]
    assert waiting["base"] == coverage_base and test_ranges == [(coverage_base, external)] and not commands
    assert waiting["restore_base"] == rollback_base
    assert Path(waiting["previous_manifests"][0]).read_text() == old_map
    assert repo.unresolved_maps.is_file()

    full_range_tested = True
    assert "no review receipt" in " ".join(host.run()["notes"])
    assert not host.on_main(queued) and not commands
    git(host.main, "fetch", "origin", "main")
    (host.state / f".reviewed-{repo.slug}-{external}.json").write_text(json.dumps({
        "verdict": "CLEAN", "tip_sha": external, "base_sha": coverage_base,
        "reviewed_blobs": host.rrc.range_blobs(host.main, coverage_base, external),
    }))
    assert host.run()["deployment"]["status"] == "verified"
    assert not host.on_main(queued) and not repo.unresolved_maps.exists()
    assert commands[-2][-1] == f"--pinned-tip={external}"
    assert commands[-1][commands[-1].index("--base") + 1] == coverage_base
    assert "--verify-all-deployed" in commands[-1]
    delivered_maps = [Path(commands[-1][index + 1]).read_text()
                      for index, arg in enumerate(commands[-1]) if arg == "--previous-manifest"]
    assert delivered_maps[0] == old_map and post_hook_map in delivered_maps
    host.run()
    assert host.on_main(queued)


def test_same_tip_waits_for_recovery_with_its_original_pre_push_map(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    _passing_promotion_tests(host, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    topic = host.branch("topic", 1)
    host.close(topic)
    _, old_map, new_map = _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    can_restore = False
    monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 0 if can_restore else 7)
    with hook.open("a") as f:
        f.write("exit 1\n")
    assert "push was refused" in " ".join(host.run()["notes"])
    for _ in range(2):
        pending = host.run()["deployment"]
        assert pending["status"] == "pending" and not host.on_main(topic)
        assert Path(pending["rollback_manifest"]).read_text() == old_map
        assert "deployment verification unresolved" in host.land.status(host.land.Repo(host.main))
    hook.unlink()
    can_restore = True
    result = host.run()
    assert not host.on_main(topic) and result["deployment"]["status"] == "verified"
    assert [Path(path).read_text() for path in result["deployment"]["previous_manifests"]] == [old_map, new_map]
    assert "deployment verification unresolved" not in host.land.status(host.land.Repo(host.main))
    assert not host.run()["landed"]
    assert not host.on_main(topic)
    host.close(topic)
    assert host.run()["landed"] == ["topic"]
    assert host.on_main(topic)


@pytest.mark.parametrize(("degenerate", "rewind"), [(False, False), (True, False), (False, True)])
def test_rollback_to_current_main_checks_the_earliest_pending_receipt_range(tmp_path, monkeypatch, degenerate, rewind):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    initial = git(host.main, "rev-parse", "HEAD")
    previous = host.commit(host.main, "unverified.txt", "earlier pending changes\n")
    rollback = host.commit(host.main, "rollback.txt", "current origin main\n")
    git(host.main, "push", "origin", "main")
    rejected = host.branch("rejected", file="candidate.txt", reviewed=False)
    tip = git(rejected, "rev-parse", "HEAD")
    pending_base = rollback if degenerate else initial
    pending_tip = rollback if degenerate else previous
    host.land.write_json(repo.pending_deployment, {"status": "pending", "base": pending_base, "tip": pending_tip})
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    host.land.write_json(repo.in_flight, {"tip": tip, "base": rollback, "previous_manifest": snapshot})
    checks = []
    accepted = False
    load = host.land._lib

    def library(name):
        module = load(name)
        if name == "test-receipt-check":
            if rewind:
                module.touches_always_review = lambda *_: True

            def scan(_state, _slug, _repo, base, end, need_full):
                checks.append((base, end))
                if degenerate or rewind:
                    assert need_full
                if accepted or base == previous:
                    return host.tmp / "too-narrow", ""
                return None, "earliest changes have no receipt"
            module.scan = scan
        return module

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *args, **kwargs: pytest.fail("the earlier pending range is untested"))
    if rewind:
        external = host.branch("external", file="external.txt", reviewed=False)
        external_tip = git(external, "rev-parse", "HEAD")
        git(external, "push", "-q", "origin", "HEAD:main")
        advanced = host.run()["deployment"]
        assert advanced["status"] == "pending" and advanced["tip"] == external_tip
        assert checks == [(pending_base, external_tip)]
        git(host.origin, "update-ref", "refs/heads/main", rollback, external_tip)
        checks.clear()
    result = host.run()
    assert checks == [(pending_base, rollback)]
    assert result["deployment"]["base"] == pending_base
    assert result["deployment"]["status"] == "pending" and repo.unresolved_maps.exists()
    if rewind:
        accepted = True
        waiting = host.run()
        assert waiting["deployment"]["status"] == "pending"
        assert "no review receipt" in " ".join(waiting["notes"])
        (host.state / f".reviewed-{repo.slug}-{rollback}.json").write_text(json.dumps({
            "verdict": "CLEAN", "tip_sha": rollback, "base_sha": pending_base,
            "reviewed_blobs": host.rrc.range_blobs(host.main, pending_base, rollback),
        }))
        monkeypatch.setattr(host.land, "deployment_command", lambda *args, **kwargs: 0)
        assert host.run()["deployment"]["status"] == "verified"
        assert checks[-1] == (pending_base, rollback)


@pytest.mark.parametrize("earlier_verify_base", [False, True])
@pytest.mark.parametrize("review_required", [False, True])
def test_external_successors_keep_the_unverified_receipt_range(tmp_path, monkeypatch, earlier_verify_base, review_required):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    initial = git(host.main, "rev-parse", "origin/main")
    live = tmp_path / ".steadfaste-fleet" / "deploy-manifest.tsv"
    live.parent.mkdir()
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(live.parent))
    previous = tmp_path / "initial-map.tsv"
    previous.write_text("initial deployed map\n")
    pending_tip = host.commit(host.main, "pending.txt", "previous deployment never verified\n")
    git(host.main, "push", "-q", "origin", "main")
    pending = {"tip": pending_tip, "base": initial, "status": "pending", "previous_manifests": [str(previous)]}
    if earlier_verify_base:
        pending.update(base=pending_tip, verify_base=initial)
    host.land.write_json(repo.pending_deployment, pending)
    checks = []
    accepted = False
    real_lib = host.land._lib

    def reject_receipt(_state, _slug, _repo, base, tip, need_full):
        checks.append((base, tip))
        if accepted or not need_full or base == pending_tip:
            return tmp_path / "test-receipt", ""
        return None, "fixture has no matching receipt"

    def library(name):
        mod = real_lib(name)
        if name == "test-receipt-check":
            mod.scan = reject_receipt
            mod.touches_always_review = lambda *_: review_required
        return mod

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *a, **k: pytest.fail("never deploy an unverified successor"))
    tips = []
    for index, name in enumerate(("first-external.txt", "second-external.txt"), 1):
        live.write_text(f"deployed map {index}\n")
        tips.append(host.commit(host.main, name, "external change\n"))
        git(host.main, "push", "-q", "origin", "main")
        result = host.run()
        assert result["deployment"]["status"] == "pending"
        assert result["deployment"]["base"] == initial
        assert [Path(p).read_text() for p in result["deployment"]["previous_manifests"]] == [
            previous.read_text(), *(f"deployed map {n}\n" for n in range(1, index + 1)),
        ]
    assert checks == [(initial, tip) for tip in tips]
    accepted = True
    if review_required:
        (host.state / f".reviewed-{repo.slug}-{tips[-1]}.json").write_text(json.dumps({
            "verdict": "CLEAN", "base_sha": initial, "tip_sha": tips[-1],
            "reviewed_blobs": host.rrc.range_blobs(host.main, initial, tips[-1]),
        }))
    commands = []
    monkeypatch.setattr(host.land, "deployment_command", lambda command, *_, **_guard: commands.append(command) or 0)
    deployment = host.run()["deployment"]
    assert deployment["status"] == "verified"
    assert checks[-1] == (initial, tips[-1])
    verify = commands[-1]
    assert [verify[index + 1] for index, arg in enumerate(verify) if arg == "--previous-manifest"] == (
        deployment["previous_manifests"])


def test_recovery_of_a_successor_with_a_new_registry_requires_its_verified_map(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet", fixture_manifest=False)
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    rejected = host.branch("rejected", file="removed.txt", reviewed=False)
    rejected_tip = git(rejected, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(rejected_tip)
    original_map = Path(snapshot).read_bytes()
    source = host.branch("successor", file="successor.txt", reviewed=False)
    expected = f"successor.txt\t{tmp_path / 'successor.txt'}\n"
    successor = host.commit(
        source, "ops/scripts/fleet-update.sh",
        f"# fleet-pinned-deploy-v1\nif [[ \"$*\" == *--print-deploy-map* ]]; then printf '%s' '{expected}'; fi\n",
    )
    git(source, "push", "-q", "origin", "HEAD:main")
    host.land.write_json(repo.in_flight, {"tip": rejected_tip, "base": base, "previous_manifest": snapshot})
    tests_pass = False
    library = host.land._lib

    def receipt_library(name):
        lib = library(name)
        if name == "test-receipt-check":
            lib.touches_always_review = lambda *_: False  # exercise the explicit registry requirement

            def scan(_state, _slug, _source, start, end, full):
                assert (start, end, full) == (base, successor, True)
                return (tmp_path / "exact-tests" if tests_pass else None), "test fixture"

            lib.scan = scan
        return lib

    monkeypatch.setattr(host.land, "_lib", receipt_library)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *a, **k: pytest.fail("unreviewed registry dispatched deployment"))
    assert "no test receipt" in " ".join(host.run()["notes"])
    tests_pass = True
    assert "no review receipt" in " ".join(host.run()["notes"])
    (host.state / f".reviewed-{repo.slug}-{successor}.json").write_text(json.dumps({
        "verdict": "CLEAN", "tip_sha": successor, "base_sha": base,
        "reviewed_blobs": host.rrc.range_blobs(source, base, successor),
    }))

    def verify_commands(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            expected_map = Path(argv[argv.index("--expected-manifest") + 1])
            assert expected_map.read_text() == expected
            assert snapshot in argv and Path(snapshot).read_bytes() == original_map
        return 0

    monkeypatch.setattr(host.land, "deployment_command", verify_commands)
    assert host.run()["deployment"]["status"] == "verified"
    assert not repo.unresolved_maps.exists()


@pytest.mark.parametrize("failure", ["", "missing updater", "advanced map", "rewound successor"])
def test_interrupted_rejected_push_recovers_deployment_without_a_branch_record(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host, missing_updater=failure == "missing updater")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    abandoned = host.branch("abandoned", file="abandoned.txt", reviewed=False)
    tip = git(abandoned, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    if failure in {"advanced map", "rewound successor"}:
        successor = host.commit(host.main, "outside-queue.txt", "successor\n")
        git(host.main, "push", "origin", "main")
        test_library = host.land._lib

        def library(name):
            lib = test_library(name)
            if name == "test-receipt-check":
                lib.scan = lambda *_: (tmp_path / "receipt", "")
            return lib

        monkeypatch.setattr(host.land, "_lib", library)
    host.land.write_json(repo.in_flight, {"tip": tip, "base": base, "previous_manifest": str(snapshot)})
    assert not repo.records()
    commands = []

    def deploy(cmd, *_, **_guard):
        commands.append(cmd)
        if cmd[0] == "env" and sum(command[0] == "env" for command in commands) == 1:
            return 2
        if cmd[0] == sys.executable and failure == "advanced map":
            return 1  # verifier rejected an incomplete installed map
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deploy)
    result = host.run()
    if failure == "missing updater":
        assert not commands and not repo.in_flight.exists() and repo.unresolved_maps.is_file()
        assert "cannot classify the recovery updater" in " ".join(result["notes"])
        return
    pending = result["deployment"]
    expected_tip = successor if failure in {"advanced map", "rewound successor"} else base
    assert pending["status"] == "pending" and pending["tip"] == expected_tip
    assert all(command[0] != sys.executable for command in commands)
    assert not repo.in_flight.exists()
    assert host.land.sweep() == 0 and host.started == [("--if-idle",)]
    if failure == "rewound successor":
        git(host.origin, "update-ref", "refs/heads/main", base, successor)
    verified = host.run()["deployment"]
    assert verified["status"] == ("pending" if failure == "advanced map" else "verified")
    if failure != "advanced map":
        assert verified["tip"] == base and commands[-2][-1] == f"--pinned-tip={base}"
        assert str(snapshot) in commands[-1] and not repo.unresolved_maps.exists()
    else:
        [verification] = [command for command in commands if command[0] == sys.executable]
        assert verification[verification.index("--tip") + 1] == successor
        assert verification[verification.index("--expected-manifest") + 1] == str(snapshot)
        assert verified["verification_exit"] == 1 and repo.unresolved_maps.exists()
    assert not host.on_main(abandoned)


@pytest.mark.parametrize("snapshot_kind", ["checksummed", "ambiguous", "empty checksum", "populated empty checksum"])
def test_historical_rejection_needs_an_identifiable_single_snapshot(tmp_path, monkeypatch, snapshot_kind):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "HEAD")
    abandoned = host.branch("abandoned", file="abandoned.txt", reviewed=False)
    tip = git(abandoned, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    if snapshot_kind != "checksummed":
        name = f"manifest-before-{tip}-.tsv" if snapshot_kind.endswith("empty checksum") else "ambiguous.tsv"
        path = tmp_path / name
        path.write_bytes(Path(snapshot).read_bytes())
        snapshot = str(path)
    journal = {"base": base, "previous_manifests": [snapshot]}
    if snapshot_kind == "populated empty checksum":
        journal.update(rejected_tip=tip, rollback_manifest=snapshot)
    host.land.write_json(repo.unresolved_maps, journal)
    commands = []
    monkeypatch.setattr(host.land, "deployment_command", lambda argv, *a, **k: commands.append(argv) or 0)
    result = host.run()
    if snapshot_kind == "checksummed":
        assert result["deployment"]["status"] == "verified" and commands
        assert result["deployment"]["rejected_tip"] == tip and not repo.unresolved_maps.exists()
    else:
        message = ("no valid recorded checksum" if snapshot_kind == "populated empty checksum"
                   else "historical recovery needs the original push journal")
        assert message in " ".join(result["notes"])
        assert repo.unresolved_maps.is_file() and not commands


@pytest.mark.parametrize("prior_status", ["verified", "pending"])
def test_recovery_fetch_failure_retains_prior_deployment_record(tmp_path, monkeypatch, prior_status):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    prior_base = git(host.main, "rev-parse", "HEAD")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    current = git(host.main, "rev-parse", "origin/main")
    prior = {"base": prior_base, "tip": current, "status": prior_status, "test_receipt": "prior-receipt"}
    host.land.write_json(repo.last, {"main": current, "deployment": prior})
    if prior_status == "pending":
        host.land.write_json(repo.pending_deployment, prior)
    prior_pending_bytes = repo.pending_deployment.read_bytes() if repo.pending_deployment.exists() else None
    abandoned = host.branch("abandoned", file="abandoned.txt", reviewed=False)
    rejected = git(abandoned, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(rejected)
    host.land.Landing(repo).keep_unresolved_deploy_map({"base": current, "tip": rejected, "previous_manifest": snapshot})

    def offline(_landing):
        raise host.land.Stop("temporary fetch failure")

    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "fetch", offline)
        transient.setattr(host.land, "deployment_command", lambda *a, **k: pytest.fail("fetch must succeed"))
        result = host.run()
    assert "temporary fetch failure" in " ".join(result["notes"])
    assert result["deployment"] == prior and repo.unresolved_maps.is_file()
    assert (repo.pending_deployment.read_bytes() if repo.pending_deployment.exists() else None) == prior_pending_bytes

    real_lib = host.land._lib
    tested_ranges = []

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            def scan(_state, _slug, _main, start, tip, _need_full):
                tested_ranges.append((start, tip))
                return tmp_path / "receipt", ""

            lib.scan = scan
        return lib

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    if prior_status == "pending":
        (host.state / f".reviewed-{repo.slug}-{current}.json").write_text(json.dumps({
            "verdict": "CLEAN", "tip_sha": current, "base_sha": prior_base,
            "reviewed_blobs": host.rrc.range_blobs(host.main, prior_base, current),
        }))
    recovered = host.run()["deployment"]
    assert recovered["status"] == "verified" and not repo.unresolved_maps.exists()
    if prior_status == "pending":
        assert tested_ranges == [(prior_base, current)]
        assert recovered["test_receipt"] == str(tmp_path / "receipt")
    else:
        assert tested_ranges == []
        assert recovered["test_receipt"] == "none-needed"


def test_same_rejected_tip_with_new_rollback_base_does_not_resume_the_old_map(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    old_base = git(host.main, "rev-parse", "HEAD")
    new_base = host.commit(host.main, "new-rollback.txt", "new base\n")
    git(host.main, "push", "origin", "main")
    topic = host.branch("rejected", file="not-installed.txt")
    rejected = git(topic, "rev-parse", "HEAD")
    live = tmp_path / ".steadfaste-fleet" / "deploy-manifest.tsv"
    live.parent.mkdir()
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(live.parent))
    snapshots = []
    for dest in ("first.py", "second.py"):
        live.write_text(f"shared.py\t{tmp_path / dest}\n")
        snapshots.append(host.land.Landing(repo).snapshot_deploy_manifest(rejected))
    first, second = snapshots
    host.land.write_json(repo.pending_deployment, {"base": old_base, "tip": old_base, "status": "pending",
                         "restore_base": old_base, "rejected_tip": rejected, "rollback_manifest": str(first),
                         "previous_manifests": [str(first)], "legacy_restore_incomplete": True})
    landing = host.land.Landing(repo)
    landing.keep_unresolved_deploy_map({"base": old_base, "tip": rejected, "previous_manifest": str(first)})
    landing.keep_unresolved_deploy_map({"base": new_base, "tip": rejected, "previous_manifest": str(second)})
    real_lib = host.land._lib

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            lib.scan = lambda *_: (tmp_path / "receipt", "")
        return lib

    verified = []

    def command(argv, *_, **_guard):
        if "--expected-manifest" in argv:
            verified.append(argv[argv.index("--expected-manifest") + 1])
        return 0

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", command)
    result = host.run()["deployment"]
    assert result["status"] == "verified" and result["restore_base"] == new_base
    assert result["rollback_manifest"] == str(second) and verified == [str(second)]
    assert {str(first), str(second)} <= set(result["previous_manifests"])


def test_a_rejection_after_a_successful_push_still_restores_the_new_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    first = host.branch("first", 1)
    host.close(first)
    live_map, expected_map, rejected_map = _rewriting_push_hook(host, monkeypatch)
    (host.hooks / "pre-push").unlink()
    first_tip = git(first, "rev-parse", "HEAD")
    real_git = host.land.git
    attempted = []

    def push(path, *args, **kwargs):
        if args[0] != "push":
            return real_git(path, *args, **kwargs)
        attempted.append(git(path, "rev-parse", "HEAD"))
        if len(attempted) == 1:
            result = real_git(path, *args, **kwargs)
            assert result.returncode == 0
            second = host.branch("second", 2)
            host.close(second)
            return result
        live_map.write_text(rejected_map)
        return subprocess.CompletedProcess(args, 1, "", "second push was rejected")

    real_lib = host.land._lib

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            lib.scan = lambda *_: (tmp_path / "receipt", "")
        return lib

    verified = []

    def command(argv, *_, **_guard):
        if argv[0] == "env":
            live_map.write_text(expected_map)
        if "--expected-manifest" in argv and "--verify-all-deployed" in argv:
            snapshot = Path(argv[argv.index("--expected-manifest") + 1])
            assert snapshot.read_text() == live_map.read_text() == expected_map
            assert "--verify-all-deployed" in argv
            verified.append(snapshot)
        return 0

    monkeypatch.setattr(host.land, "git", push)
    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", command)
    first_landing = host.run()
    assert len(attempted) == 1 and first_landing["landed"] == ["first"]
    assert first_landing["deployment"]["status"] == "verified"
    result = host.run()
    assert len(attempted) == 2 and not result["landed"]
    assert result["deployment"]["restore_base"] == first_tip and len(verified) == 1
    assert not repo.unresolved_maps.exists()


def test_a_rejected_legacy_push_does_not_retry_against_an_advanced_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = host.commit(host.main, "ops/scripts/fleet-update.sh", "exit 0\n")
    git(host.main, "push", "origin", "main")
    ready = host.branch("ready", 1)
    external = host.branch("external", file="external.txt")
    host.close(ready)
    repo = host.land.Repo(host.main)
    real_git = host.land.git
    pushed = []

    def push(path, *args, **kwargs):
        if args[0] != "push":
            return real_git(path, *args, **kwargs)
        pushed.append(path)
        if len(pushed) == 1:
            git(external, "push", "origin", "HEAD:refs/heads/main")
        return subprocess.CompletedProcess(args, 1, "", "remote advanced")

    monkeypatch.setattr(host.land, "git", push)
    _passing_promotion_tests(host, monkeypatch)
    result = host.run()
    assert len(pushed) == 1 and not host.on_main(ready)
    assert json.loads(repo.unresolved_maps.read_text())["restore_base"] == base
    assert "deployment recovery must verify before retry" in " ".join(result["notes"])


def test_deployment_only_sweep_runs_with_recurring_locks_on_other_worktrees(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    tip = git(host.main, "rev-parse", "HEAD")
    host.land.write_json(repo.last, {"repo": str(host.main)})
    host.land.write_json(repo.pending_deployment, {"tip": tip, "base": tip, "status": "pending"})
    other = host.branch("unrelated", file="unrelated.txt")
    assert not repo.records()
    for _ in range(2):
        host.lock(other)
        host.land.sweep()
    main_lock = host.lock(host.main)
    host.land.sweep()
    assert main_lock.is_file()
    assert host.started == [("--if-idle",), ("--if-idle",)]


@pytest.mark.parametrize("interruption", ["before enable", "before cleanup"])
def test_verified_legacy_recovery_finishes_after_restart_without_redeploying(tmp_path, monkeypatch, interruption):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    source_record = tmp_path / ".steadfaste-fleet" / "state" / "source-dir"
    source_record.parent.mkdir(parents=True)
    source_record.write_text(str(host.main) + "\n")
    legacy = host.commit(host.main, "ops/scripts/fleet-update.sh", "exit 0\n")
    git(host.main, "push", "origin", "main")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    rejected = host.branch("rejected", file="rejected.txt", reviewed=False)
    rejected_tip = git(rejected, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(rejected_tip)
    host.land.write_json(repo.in_flight, {"tip": rejected_tip, "base": legacy, "previous_manifest": snapshot})
    invocations = []

    def deploy(argv, *args, **kwargs):
        invocations.append(argv)
        return 0

    normal_git = host.land.git
    normal_unlink = Path.unlink

    def interrupt_enable(path, *args, **kwargs):
        if args == ("config", "--local", "fleet.autoland", "true"):
            assert host.land.read_json(repo.last)["deployment"]["status"] == "verified"
            assert repo.recovery_paused()
            raise KeyboardInterrupt()
        return normal_git(path, *args, **kwargs)

    def interrupt_cleanup(path, *args, **kwargs):
        if path == repo.unresolved_maps:
            assert host.land.read_json(repo.last)["deployment"]["status"] == "verified"
            assert repo.enabled()
            raise KeyboardInterrupt()
        return normal_unlink(path, *args, **kwargs)

    monkeypatch.setattr(host.land, "deployment_command", deploy)
    with monkeypatch.context() as stop:
        if interruption == "before enable":
            stop.setattr(host.land, "git", interrupt_enable)
        else:
            stop.setattr(Path, "unlink", interrupt_cleanup)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    assert len(invocations) == 3 and repo.unresolved_maps.exists()
    verified = host.land.read_json(repo.last)["deployment"]
    assert verified["status"] == "verified" and verified["tip"] == legacy
    restarted = host.run()
    assert restarted["deployment"]["verified_at"] == verified["verified_at"]
    assert len(invocations) == 3 and repo.enabled() and not repo.unresolved_maps.exists()


@pytest.mark.parametrize("failure", [
    "", "no-receipt", "authorization", "authority-unsupported", "partial-update", "verification", "wrong-map", "remote-advance",
    "worker-replaced", "damaged-snapshot",
])
def test_rejected_first_rollout_restores_the_legacy_tip_without_moving_local_main(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    previous_base = git(host.main, "rev-parse", "HEAD")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    deploy = tmp_path / ".steadfaste-fleet"
    (deploy / "state").mkdir(parents=True)
    (deploy / "state/source-dir").write_text(str(host.main) + "\n")
    installed = deploy / "payload.txt"
    manifest = deploy / "deploy-manifest.tsv"
    manifest.write_text(f"payload.txt\t{installed}\n")
    installed.write_text("legacy bytes\n")
    updater = host.main / "ops/scripts/fleet-update.sh"
    updater.parent.mkdir(parents=True)
    changed_during_update = {
        "": f'printf "raise SystemExit(91)\\n" > "{host.scripts / "fleet-land.py"}"\n',
        "partial-update": f'printf "partial update\\n" > "{installed}"\nexit 7\n',
        "damaged-snapshot": f'printf "partial update\\n" > "{installed}"\nexit 7\n',
        "worker-replaced": (f'if [[ ! -f "{tmp_path / "stopped"}" ]]; then\n'
                            f'  touch "{tmp_path / "stopped"}"\n'
                            f'  printf "raise SystemExit(91)\\n" > "{host.scripts / "fleet-land.py"}"\n'
                            '  exit 7\nfi\n'),
        "wrong-map": f'printf "# missing mapping\\n" > "{manifest}"\n',
        "remote-advance": f'git -C "{host.main}" push origin HEAD:refs/heads/main\n',
    }.get(failure, "")
    updater.write_text(
        'set -eu\n[ "$#" -eq 0 ]\n[ -d "$FLEET_REPO/.git" ]\n[ "$(pwd -P)" = "$FLEET_REPO" ]\n'
        f'cp "$FLEET_REPO/payload.txt" "{installed}"\n' + changed_during_update)
    (updater.parent / "fleet-dogfood.sh").write_text(
        '#!/bin/bash\nfor arg in "$@"; do\n'
        '  case "$arg" in --quiet) ;; *) echo "unknown arg: $arg"; exit 2 ;; esac\n'
        'done\nexit 3\n')
    (host.main / "AGENTS.md").write_text("legacy checkout\n")
    base = host.commit(host.main, "payload.txt", "legacy bytes\n")
    git(host.main, "push", "origin", "main")

    verifier = host.main / "ops/scripts/manage/verify-landed.py"
    verifier.parent.mkdir()
    shutil.copy(SCRIPTS / "fleet-land.py", updater.parent)
    (updater.parent / "lib").mkdir()
    shutil.copy(SCRIPTS / "lib/heavy-slot.py", updater.parent / "lib")
    for name in ("test-receipt-check.py", "test-select.py", "always-review-paths.txt"):
        shutil.copy(SCRIPTS / "lib" / name, updater.parent / "lib")
    verifier.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"assert sys.argv[sys.argv.index('--tip') + 1] == {base!r}\n"
        "assert '--verify-all-deployed' in sys.argv\n"
        "expected = Path(sys.argv[sys.argv.index('--expected-manifest') + 1])\n"
        "assert str(expected) == sys.argv[sys.argv.index('--previous-manifest') + 1]\n"
        f"assert expected.read_bytes() == Path({str(manifest)!r}).read_bytes()\n"
        f"assert Path({str(installed)!r}).read_text() == 'legacy bytes\\n'\n"
        f"raise SystemExit({2 if failure == 'verification' else 0})\n")
    if failure != "authority-unsupported":
        (updater.parent / "fleet-dogfood.sh").write_text(
            f'#!/bin/bash\n[[ "$1" == --authorize-only ]] && exit {1 if failure == "authorization" else 0}\n'
            'exit 3\n')
    attempted = host.commit(host.main, "payload.txt", "candidate bytes\n")
    before = host.land.Landing(repo).snapshot_deploy_manifest(attempted)
    hook = host.hooks / "pre-push"
    hook.write_text(f'#!/bin/bash\nprintf "candidate bytes\\n" > "{installed}"\nexit 1\n')
    hook.chmod(0o755)
    assert host.land.git(host.main, "push", "origin", "HEAD:refs/heads/main").returncode != 0
    assert installed.read_text() == "candidate bytes\n"
    hook.unlink()
    host.land.write_json(repo.in_flight, {"tip": attempted, "base": base, "previous_manifest": before})
    if failure in {"", "no-receipt"}:
        real_lib = host.land._lib
        if failure == "no-receipt":
            host.land.write_json(repo.pending_deployment, {"base": previous_base, "tip": base, "status": "pending"})

        def without_receipt(name):
            module = real_lib(name)
            if name == "test-receipt-check":
                module.scan = lambda *_: (None, "missing receipt")
            return module

        monkeypatch.setattr(host.land, "_lib", without_receipt)

    result = host.run()["deployment"]
    assert result["status"] == ("pending" if failure else "verified")
    if not failure:
        assert result["test_receipt"] == "none-needed"
    assert result["tip"] == base
    # The old target rejects new flags, but only the pinned rejected candidate
    # can authorize running that older updater.
    assert git(host.main, "show", f"{base}:ops/scripts/fleet-dogfood.sh").count("unknown arg") == 1
    assert git(host.main, "rev-parse", "origin/main") == (attempted if failure == "remote-advance" else base)
    assert git(host.main, "rev-parse", "HEAD") == attempted
    expected = {"authorization": "candidate bytes\n", "authority-unsupported": "candidate bytes\n",
                "no-receipt": "candidate bytes\n", "partial-update": "partial update\n", "damaged-snapshot": "partial update\n"}
    assert installed.read_text() == expected.get(failure, "legacy bytes\n")
    assert (deploy / "state/source-dir").read_text().strip() == str(host.main)
    assert not repo.in_flight.exists()
    assert repo.unresolved_maps.exists() is bool(failure)
    assert repo.enabled() is (failure in {"", "no-receipt", "authorization", "authority-unsupported"})
    if failure:
        assert result["legacy_restore_incomplete"]
        assert (Path(repo.common) / "fleet-legacy-recovery" / base).is_dir() is (
            failure not in {"authorization", "authority-unsupported", "no-receipt"})
        def publish_only(_landing, _records, *, publish_only=False, **_options):
            assert publish_only, "no promotion until restoration verifies"
            return True

        monkeypatch.setattr(host.land.Landing, "attempt", publish_only)
        if failure == "damaged-snapshot":
            Path(before).write_text("foreign.txt\t/replaced\n")
        if failure == "worker-replaced":
            assert (host.scripts / "fleet-land.py").read_text() == "raise SystemExit(91)\n"
            restart = subprocess.run([sys.executable, str(SCRIPTS / "fleet-land.py"), "run", "--repo", str(host.main)],
                                     capture_output=True, text=True, timeout=45)
            assert restart.returncode == 0, restart.stdout + restart.stderr
            retried = json.loads(repo.last.read_text())
            assert repo.enabled() and not repo.recovery_paused() and not repo.unresolved_maps.exists()
            assert installed.read_text() == "legacy bytes\n"
        else:
            retried = host.run()
        assert retried["deployment"]["status"] == ("verified" if failure == "worker-replaced" else "pending")
        if failure == "damaged-snapshot":
            assert "does not match its recorded checksum" in " ".join(retried["notes"])
            assert repo.unresolved_maps.exists()
        if failure == "remote-advance":
            assert retried["deployment"]["tip"] == attempted
            assert "no test receipt" in " ".join(retried["notes"])


@pytest.mark.parametrize("prior_status", ["verified", "pending", "earlier-rejection", "missing-earlier-supervisor"])
def test_rejected_hook_mutation_restores_the_previous_range(tmp_path, monkeypatch, prior_status):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    previous_base = git(host.main, "rev-parse", "HEAD")
    governed = host.commit(host.main, "installed.txt", "current governed revision\n")
    git(host.main, "push", "-q", "origin", "main")
    evidence = tmp_path / "original-test-receipt"
    evidence.write_text("{}")
    prior = {"tip": governed, "base": previous_base, "status": prior_status, "test_receipt": str(evidence)}
    path = "ops/scripts/fleet-land.py"
    worker = (host.main / path).read_text()
    if prior_status in {"earlier-rejection", "missing-earlier-supervisor"}:
        older = host.branch("older-rejection", file="older-change.txt", reviewed=False)
        if prior_status == "missing-earlier-supervisor":
            (older / path).unlink()
            old_rejected = host.commit(older, "older-change.txt", "previous recovery source became unavailable\n")
        else:
            old_rejected = host.commit(older, path, worker + "\n# older rejected supervisor\n")
        prior.update(status="pending", restore_base=previous_base, rejected_tip=old_rejected,
                     legacy_restore_incomplete=True)
    host.land.write_json(repo.last, {"repo": str(host.main), "landed": [], "deployment": prior})
    topic = host.branch("abandoned", file="unlanded.txt", reviewed=False)
    attempted = host.commit(topic, path, worker + "\n# current rejected supervisor\n")
    live_map, old_map, unlanded_map = _rewriting_push_hook(host, monkeypatch)
    with (host.hooks / "pre-push").open("a") as hook:
        hook.write("exit 1\n")
    snapshots = host.land.Landing(repo)
    before = snapshots.snapshot_deploy_manifest(attempted)
    host.land.write_json(repo.in_flight, {"tip": attempted, "base": governed, "previous_manifest": before})
    assert host.land.git(topic, "push", "origin", "HEAD:refs/heads/main").returncode != 0
    assert live_map.read_text() == unlanded_map
    assert not repo.records()

    real_lib = host.land._lib
    checked_deploy_bases = []
    saw_receipt_request = []
    first_verify_base = governed if prior_status == "verified" else previous_base

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            def accepted(_state, _slug, _repo, base, tip, _need_full):
                saw_receipt_request.append((base, tip))
                if prior_status == "verified":
                    return None, "original receipt has expired"
                return (evidence, "") if (base, tip) == (previous_base, governed) else (None, "wrong range")
            lib.scan = accepted
        return lib

    def command(args, *_, **guard):
        assert guard["guard_script"].read_text().endswith("# current rejected supervisor\n")
        if args[0] == "bash":
            assert args[-1] == "--authorize-only"
        elif args[0] == "env":
            assert args[-1] == f"--pinned-tip={governed}"
            live_map.write_text(old_map)
        else:
            expected_base = governed if checked_deploy_bases else first_verify_base
            assert args[args.index("--base") + 1] == expected_base and before in args
            checked_deploy_bases.append(args[args.index("--deploy-base") + 1] if "--deploy-base" in args else None)
        return 0

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", command)
    restored = host.run()["deployment"]
    assert restored["status"] == "verified"
    expected_evidence = real_lib("test-receipt-check").NONE_NEEDED if prior_status == "verified" else evidence
    assert restored["test_receipt"] == str(expected_evidence)
    assert restored["restore_base"] == governed and restored["rejected_tip"] == attempted
    assert live_map.read_text() == old_map and not host.on_main(topic)
    host.land.write_json(repo.in_flight, {"tip": attempted, "base": governed, "previous_manifest": before})
    assert host.land.git(topic, "push", "origin", "HEAD:refs/heads/main").returncode != 0
    assert live_map.read_text() == unlanded_map
    retried = host.run()["deployment"]
    assert retried["status"] == "verified"
    assert restored["attempt_id"] and retried["attempt_id"] and restored["attempt_id"] != retried["attempt_id"]
    assert retried["rollback_manifest"] == restored["rollback_manifest"]
    assert retried["rollback_digest"] == restored["rollback_digest"]
    assert live_map.read_text() == old_map and not repo.unresolved_maps.exists()
    assert checked_deploy_bases == [previous_base if prior_status != "verified" else None, None]


    assert saw_receipt_request == ([] if prior_status == "verified" else [(previous_base, governed)])
