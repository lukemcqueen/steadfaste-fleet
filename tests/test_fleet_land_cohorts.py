"""Git fixtures for the release worker's retained source cohorts."""

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from test_fleet_land import Host, git


@pytest.mark.parametrize("publish_only", [False, True])
@pytest.mark.parametrize("assembly", ["combined", "replaced", "divergent", "nested", "descendant", "linear"])
def test_named_retained_candidate_cannot_reintroduce_withdrawn_work(
    tmp_path, monkeypatch, publish_only, assembly,
):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    host.close(one)
    if assembly == "divergent":
        host.commit(host.main, "advanced-main.txt", "create a divergent single-source merge")
        git(host.main, "push", "-q", "origin", "main")
    else:
        if assembly == "linear":
            two = host.tmp / "linear"
            git(host.main, "worktree", "add", "-qb", "two", str(two), git(one, "rev-parse", "HEAD"))
            host.receipt(two, host.commit(two, "second.py", "linear successor"))
        else:
            two = host.branch("two", file="second.py")
        host.close(two)
    repo = host.land.Repo(host.main)
    landing = host.land.Landing(repo)
    base = landing.fetch()
    reviewed = landing.candidates()
    named = host.tmp / "named-candidate"
    git(host.main, "worktree", "add", "-q", "-b", "named-candidate", str(named), base)
    first_tip = git(one, "rev-parse", "HEAD")
    git(named, "merge", "--no-edit", first_tip)
    if assembly != "divergent":
        git(named, "merge", "--no-edit", git(two, "rev-parse", "HEAD"))
    tip = git(named, "rev-parse", "HEAD")
    assert tip != first_tip
    landing.retain_combined_review(base, tip, reviewed)
    host.receipt(named, tip)
    host.close(named)
    if assembly in {"replaced", "divergent"}:
        other = host.branch("other", file="unrelated.py")
        host.close(other)
        other_tip = git(other, "rev-parse", "HEAD")
        later = [record for record in landing.candidates() if record["branch"] == "other"]
        landing.retain_combined_review(base, other_tip, later)
        assert git(host.main, "rev-parse", host.land.COMBINED_REVIEW_REF) == other_tip
    if assembly == "nested":
        other = host.branch("other", file="unrelated.py")
        host.close(other)
        outer = host.tmp / "outer-candidate"
        git(host.main, "worktree", "add", "-q", "-b", "outer-candidate", str(outer), tip)
        git(outer, "merge", "--no-edit", git(other, "rev-parse", "HEAD"))
        outer_tip = git(outer, "rev-parse", "HEAD")
        parts = [record for record in landing.candidates() if record["branch"] in {"named-candidate", "other"}]
        landing.retain_combined_review(base, outer_tip, parts)
        host.receipt(outer, outer_tip)
        host.close(outer)
    if assembly in {"descendant", "linear"}:
        descendant = host.commit(named, "descendant.py", "one more commit after retained assembly")
        host.receipt(named, descendant)
        host.close(named)
    host.close(one, hold="withdraw first change")
    ready = landing.candidates()
    if assembly in {"nested", "descendant", "linear"}:
        selected = "outer-candidate" if assembly == "nested" else "named-candidate"
        ready = [record for record in ready if record["branch"] == selected]
    with pytest.raises(host.land.Stop, match="includes withdrawn source work"):
        landing.attempt(ready, publish_only=publish_only)
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base
    assert not host.runs()


def test_named_aggregate_can_land_in_fallback_when_its_constituents_are_still_eligible(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    two = host.branch("two", file="second.py")
    failing = host.branch("failing", file="fails.py")
    landing = host.land.Landing(host.land.Repo(host.main))
    base = git(host.origin, "rev-parse", "main")
    named = host.tmp / "named-candidate"
    git(host.main, "worktree", "add", "-q", "-b", "named-candidate", str(named), base)
    git(named, "merge", "--no-edit", git(one, "rev-parse", "HEAD"))
    git(named, "merge", "--no-edit", git(two, "rev-parse", "HEAD"))
    tip = git(named, "rev-parse", "HEAD")
    host.receipt(named, tip)
    for branch in (named, one, two):
        host.close(branch)
    landing.retain_combined_review(base, tip, [rec for rec in landing.candidates() if rec["branch"] != "named-candidate"])
    host.close(failing)
    host.runner('test ! -f fails.py')
    actual = host.land.git
    held = []

    def hold_source(tree, *args, **kwargs):
        if args[:3] == ("push", "origin", f"{tip}:refs/heads/main"):
            held.append(host.close(one, hold="withdraw after reservation"))
        return actual(tree, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", hold_source)
    result = host.run()
    assert len(held) == 1 and "already has a promotion reserved" in held[0]
    assert result["landed"] == ["named-candidate"]
    assert git(host.origin, "rev-parse", "main") == tip
    assert host.on_main(one) and host.on_main(two) and not host.on_main(failing)


def test_retained_candidate_tracks_only_the_successfully_merged_records(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", 1)
    conflict = host.branch("conflict", 1)
    host.close(one)
    host.close(conflict)
    landing = host.land.Landing(host.land.Repo(host.main))
    assert landing.attempt(landing.candidates(), publish_only=True)
    tip = git(one, "rev-parse", "HEAD")
    assert host.land.read_json(landing.repo.pending_combined_review)["cohort"] == [["one", tip]]
    host.close(conflict, hold="withdraw the conflicting branch")
    named = host.tmp / "named-candidate"
    git(host.main, "worktree", "add", "-q", "-b", "named-candidate", str(named), tip)
    host.close(named)
    assert landing.attempt(landing.candidates(), publish_only=True)
    assert landing.result["candidate"]["tip"] == tip


@pytest.mark.parametrize("publish_only", [False, True])
def test_replaced_same_tip_cohort_still_checks_withdrawal_for_descendants(tmp_path, monkeypatch, publish_only):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    base, tip = git(host.origin, "rev-parse", "main"), git(one, "rev-parse", "HEAD")
    two = host.tmp / "second"
    git(host.main, "worktree", "add", "-qb", "two", str(two), tip)
    for branch in (one, two):
        host.close(branch)
    landing = host.land.Landing(host.land.Repo(host.main))
    landing.retain_combined_review(base, tip, landing.candidates())
    other = host.branch("other", file="unrelated.py")
    host.close(other)
    later = [record for record in landing.candidates() if record["branch"] == "other"]
    landing.retain_combined_review(base, git(other, "rev-parse", "HEAD"), later)
    descendant = host.commit(two, "further.py", "a descendant of both original sources")
    host.receipt(two, descendant)
    host.close(two)
    host.close(one, hold="withdraw the first source")
    ready = [record for record in landing.candidates() if record["branch"] == "two"]
    with pytest.raises(host.land.Stop, match="includes withdrawn source work"):
        landing.attempt(ready, publish_only=publish_only)
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("publish_only", [False, True])
def test_repeated_retention_keeps_a_new_same_tip_source(tmp_path, monkeypatch, publish_only):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    base, tip = git(host.origin, "rev-parse", "main"), git(one, "rev-parse", "HEAD")
    for branch in ("two", "three"):
        tree = host.tmp / branch
        git(host.main, "worktree", "add", "-qb", branch, str(tree), tip)
        if branch == "two":
            host.close(tree)
    host.close(one)
    landing = host.land.Landing(host.land.Repo(host.main))
    landing.retain_combined_review(base, tip, landing.candidates())
    three = host.tmp / "three"
    host.close(three)
    landing.retain_combined_review(base, tip, landing.candidates())
    host.close(three, hold="withdraw the newly added source")
    with pytest.raises(host.land.Stop, match="includes withdrawn source work"):
        landing.attempt(landing.candidates(), publish_only=publish_only)
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("hold_successor", [False, True])
def test_retained_cohort_accepts_a_reviewed_fast_forward_of_its_source(tmp_path, monkeypatch, hold_successor):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    base, earlier = git(host.origin, "rev-parse", "main"), git(one, "rev-parse", "HEAD")
    two = host.tmp / "second"
    git(host.main, "worktree", "add", "-qb", "two", str(two), earlier)
    tip = host.commit(two, "second.py", "a source that contains the first")
    host.receipt(two, tip)
    for branch in (one, two):
        host.close(branch)
    landing = host.land.Landing(host.land.Repo(host.main))
    landing.retain_combined_review(base, tip, landing.candidates())
    new_tip = host.commit(one, "further.py", "new reviewed work on the first source")
    host.receipt(one, new_tip)
    host.close(one)
    ready = [record for record in landing.candidates() if record["branch"] == "two"]
    actual = host.land.git
    held = []

    def hold_new_work(tree, *args, **kwargs):
        if hold_successor and args[:3] == ("push", "origin", f"{tip}:refs/heads/main"):
            held.append(host.close(one, hold="withdraw only the new commit"))
        return actual(tree, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", hold_new_work)
    assert landing.attempt(ready)
    assert git(host.origin, "rev-parse", "main") == tip
    assert not host.on_main(one)
    if hold_successor:
        assert len(held) == 1 and "held back" in held[0]
        assert not landing.repo.record_path("one").exists()
        host.run()
        assert git(host.origin, "rev-parse", "main") == tip


@pytest.mark.parametrize("publish_only", [False, True])
def test_unreadable_cohort_cannot_be_replaced_by_current_sources(tmp_path, monkeypatch, publish_only):
    host = Host(tmp_path, monkeypatch, publish=True)
    topic = host.branch("topic", file="protected.py")
    base, tip = git(host.origin, "rev-parse", "main"), git(topic, "rev-parse", "HEAD")
    host.close(topic)
    alias = host.tmp / "alias"
    git(host.main, "worktree", "add", "-qb", "alias", str(alias), tip)
    host.close(alias)
    landing = host.land.Landing(host.land.Repo(host.main))
    ready = landing.candidates()
    landing.retain_combined_review(base, tip, ready)
    record = landing.repo.dir / f"combined-cohort-{tip}.json"
    record.write_text("invalid JSON")
    with pytest.raises(host.land.Stop, match="cohort evidence.*unreadable or malformed"):
        landing.retain_combined_review(base, tip, ready)
    with pytest.raises(host.land.Stop, match="cohort evidence.*unreadable or malformed"):
        landing.attempt(ready, publish_only=publish_only)
    assert record.read_text() == "invalid JSON"
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base


def test_fleet_receipt_withdrawn_after_tests_prevents_promotion(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet", publish=True)
    topic = host.branch("topic", 1)
    base, tip = git(host.origin, "rev-parse", "main"), git(topic, "rev-parse", "HEAD")
    host.close(topic)
    receipt = host.test_receipt(topic)
    landing_class = host.land.Landing
    snapshot = landing_class.snapshot_deploy_manifest

    def withdraw(landing, candidate):
        result = snapshot(landing, candidate)
        receipt.unlink()
        return result

    monkeypatch.setattr(landing_class, "snapshot_deploy_manifest", withdraw)
    result = host.run()
    assert "test receipt coverage changed before promoting" in " ".join(result["notes"])
    assert not host.runs()
    assert result["candidate"]["tip"] == tip
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("selection_changes", [False, True])
def test_fleet_full_receipt_replaced_during_reservation_lock_blocks_promotion(
    tmp_path, monkeypatch, selection_changes,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet", publish=True)
    topic = host.branch("topic", file="conftest.py")
    base, tip = git(host.origin, "rev-parse", "main"), git(topic, "rev-parse", "HEAD")
    host.close(topic)
    receipt = host.test_receipt(topic)
    lock = host.land.Repo.queue_lock
    tried = host.land.Landing.tests
    tested = False
    checks = []
    pinned = host.land._pinned_receipt_lib

    def policy(name, tree):
        lib = pinned(name, tree)
        if name == "test-receipt-check":
            scan = lib.scan

            def observe(state, slug, repo, start, head, full=False):
                checks.append(full)
                return scan(state, slug, repo, start, head, full)

            lib.scan = observe
        return lib

    def test_then_wait(*args, **kwargs):
        nonlocal tested
        result = tried(*args, **kwargs)
        tested = True
        return result

    @contextmanager
    def replace_while_waiting(repo):
        nonlocal tested
        if tested:
            data = json.loads(receipt.read_text())
            data["kind"] = "targeted"
            receipt.write_text(json.dumps(data))
            tested = False
        with lock(repo) as fd:
            yield fd

    select = host.land.Landing.needs_full_tests
    selections = []

    def change_first_selection(landing, tree, start, require_full=False, **kwargs):
        selections.append(require_full)
        if selection_changes and len(selections) == 1:
            return False
        return select(landing, tree, start, require_full, **kwargs)

    monkeypatch.setattr(host.land, "_pinned_receipt_lib", policy)
    monkeypatch.setattr(host.land.Landing, "needs_full_tests", change_first_selection)
    monkeypatch.setattr(host.land.Landing, "tests", test_then_wait)
    monkeypatch.setattr(host.land.Repo, "queue_lock", replace_while_waiting)
    result = host.run()
    assert "test receipt coverage changed before promoting" in " ".join(result["notes"])
    assert checks == [True, True] and not host.runs()
    assert selections == [False, not selection_changes, True]
    assert result["candidate"]["tip"] == tip
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("reconcile", [False, True])
def test_fleet_uses_candidate_selector_for_tests_and_deployment_receipts(tmp_path, monkeypatch, reconcile):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet", publish=True)
    topic = host.branch("topic", 1)
    candidate_selector = topic / "ops/scripts/lib/test-select.py"
    candidate_selector.parent.mkdir(parents=True)
    changed_selection = tmp_path / "selector-now-targeted"
    tip = host.commit(topic, str(candidate_selector.relative_to(topic)),
                      f"from pathlib import Path\nraise SystemExit(0 if Path({str(changed_selection)!r}).exists() else 3)")
    base = git(host.origin, "rev-parse", "main")
    host.receipt(topic, tip)
    host.close(topic)
    load = host.land._pinned_receipt_lib
    checks = []

    def load_policy(name, tree):
        lib = load(name, tree)
        if name == "test-receipt-check":
            lib.__file__ = str(tree / "ops/scripts/lib/test-receipt-check.py")
            lib.touches_always_review = lambda *_: False

            def scan(_state, _slug, _tree, _base, _tip, need_full=False):
                checks.append(need_full)
                if len(checks) == 1 or len(checks) >= 4:
                    return (None, "fixture only has targeted coverage") if need_full else ("targeted", "")
                return "passing-full-receipt", ""

            lib.scan = scan
        return lib

    monkeypatch.setattr(host.land, "_pinned_receipt_lib", load_policy)
    host.runner("exit 0")
    landing = host.land.Landing(host.land.Repo(host.main))
    assert landing.attempt(landing.candidates())
    assert host.runs() == [f"fleet-test.sh --full --alone --base {base}"]
    assert git(host.origin, "rev-parse", "main") == tip
    repo = landing.repo
    pending = host.land.read_json(repo.pending_deployment)
    assert pending["accepted_push"]["require_full_tests"] is True
    changed_selection.touch()
    restarted = host.land.Landing(repo)
    if reconcile:
        repo.pending_deployment.unlink()
        repo.last.unlink()
        host.land.write_json(repo.in_flight, pending["accepted_push"])
        restarted = host.land.Landing(repo)
        restarted.reconcile_push(tip)
        pending = restarted.result["deployment"]
    assert pending["accepted_push"]["require_full_tests"] is True
    assert not restarted.admit_deployment(pending, topic, topic, False)
    assert pending["status"] == "pending" and checks == [True, True, True, True]


def test_single_source_fast_forward_can_move_to_a_replacement_branch(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, publish=True)
    topic = host.branch("topic", 1)
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    landing = host.land.Landing(host.land.Repo(host.main))
    assert landing.attempt(landing.candidates(), publish_only=True)
    git(topic, "branch", "-m", "replacement")
    host.close(topic)
    assert host.run()["landed"] == ["replacement"]
    assert git(host.origin, "rev-parse", "main") == tip


def test_stalled_landing_selector_is_bounded_without_promotion(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, publish=True)
    topic = host.branch("topic", 1)
    host.close(topic)
    base = git(host.origin, "rev-parse", "main")
    timed = host.land._timed_command
    selector = tmp_path / "stalled-selector.py"
    selector.write_text("import time\ntime.sleep(120)\n")

    def shorten(command, limit, *args, **kwargs):
        if Path(command[1]).name == "test-select.py":
            assert limit == 30
            return timed([command[0], str(selector)], 0.5, *args, **kwargs)
        return timed(command, limit, *args, **kwargs)

    monkeypatch.setattr(host.land, "_timed_command", shorten)
    result = host.run()
    assert "could not select landing tests (exit 124)" in " ".join(result["notes"])
    assert not result["landed"] and not host.runs()
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("publish_only", [False, True])
@pytest.mark.parametrize("damage", ["missing cohort", "missing tip", "empty tip", "nonancestor"])
def test_incomplete_pending_cohort_is_not_treated_as_single_source(tmp_path, monkeypatch, publish_only, damage):
    host = Host(tmp_path, monkeypatch, publish=True)
    topic = host.branch("topic", 1)
    base, tip = git(host.origin, "rev-parse", "main"), git(topic, "rev-parse", "HEAD")
    host.close(topic)
    landing = host.land.Landing(host.land.Repo(host.main))
    ready = landing.candidates()
    landing.retain_combined_review(base, tip, ready)
    pending = host.land.read_json(landing.repo.pending_combined_review)
    if damage == "missing cohort":
        pending.pop("cohort")
    elif damage == "missing tip":
        pending.pop("tip")
    elif damage == "empty tip":
        pending["tip"] = ""
    else:
        other = host.branch("other", file="second.py")
        host.close(other)
        pending["cohort"].append(["other", git(other, "rev-parse", "HEAD")])
        ready = landing.candidates()
    host.land.write_json(landing.repo.pending_combined_review, pending)
    with pytest.raises(host.land.Stop, match="retained cohort evidence"):
        landing.attempt(ready, publish_only=publish_only)
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("publish_only", [False, True])
@pytest.mark.parametrize("schema", ["valid", "missing", "corrupt"])
def test_pending_provenance_supplements_a_partial_saved_cohort(tmp_path, monkeypatch, publish_only, schema):
    host = Host(tmp_path, monkeypatch, publish=True)
    one = host.branch("one", file="first.py")
    base, tip = git(host.origin, "rev-parse", "main"), git(one, "rev-parse", "HEAD")
    for name in ("two", "three"):
        tree = host.tmp / name
        git(host.main, "worktree", "add", "-qb", name, str(tree), tip)
        host.close(tree)
    host.close(one)
    landing = host.land.Landing(host.land.Repo(host.main))
    landing.retain_combined_review(base, tip, landing.candidates())
    path = landing.repo.dir / f"combined-cohort-{tip}.json"
    partial = host.land.read_json(path)
    partial["cohort"] = [source for source in partial["cohort"] if source[0] != "three"]
    host.land.write_json(path, partial)
    host.close(host.tmp / "three", hold="withdraw the source recorded by the pending record")
    expected = "includes withdrawn source work"
    if schema != "valid":
        pending = host.land.read_json(landing.repo.pending_combined_review)
        if schema == "missing":
            pending.pop("version")
        else:
            pending["version"] = "2"
        host.land.write_json(landing.repo.pending_combined_review, pending)
        expected = "cohort evidence.*unreadable or malformed"
    with pytest.raises(host.land.Stop, match=expected):
        landing.attempt(landing.candidates(), publish_only=publish_only)
    assert not git(host.origin, "for-each-ref", "refs/heads/ci/")
    assert git(host.origin, "rev-parse", "main") == base


def test_deployment_range_planning_does_not_narrow_on_git_error(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, publish=True)
    first = git(host.main, "rev-parse", "HEAD")
    second = host.commit(host.main, "later.py", "the unresolved push base")
    tip = host.commit(host.main, "newer.py", "a newer candidate")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    host.land.write_json(repo.unresolved_maps, {"base": second})
    landing = host.land.Landing(repo)
    pending = {"status": "pending", "base": first, "tip": first, "external_successor": True}
    landing.result["deployment"] = pending
    actual = host.land.git

    def broken(tree, *args, **kwargs):
        if args == ("merge-base", "--is-ancestor", first, second):
            return subprocess.CompletedProcess(args, 128, "", "ancestry unavailable")
        return actual(tree, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", broken)
    with pytest.raises(host.land.Stop, match="ancestry unavailable"):
        landing.plan_deployment(second, tip, tip)
    assert landing.result["deployment"] == pending


@pytest.mark.parametrize("rewound", [False, True])
def test_replaying_an_already_persisted_push_preserves_targeted_coverage(tmp_path, monkeypatch, rewound):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    topic = host.branch("topic", 1)
    base, tip = git(host.origin, "rev-parse", "main"), git(topic, "rev-parse", "HEAD")
    host.close(topic)
    receipt = host.test_receipt(topic)
    data = json.loads(receipt.read_text())
    data["kind"] = "targeted"
    receipt.write_text(json.dumps(data))
    landing = host.land.Landing(host.land.Repo(host.main))
    assert landing.attempt(landing.candidates())
    repo = landing.repo
    before = host.land.read_json(repo.pending_deployment)
    assert before["accepted_push"]["require_full_tests"] is False
    assert "verify_base" not in before
    if rewound:
        git(host.origin, "update-ref", "refs/heads/main", base, tip)
        with pytest.raises(host.land.Stop, match="origin/main rewound"):
            landing.fetch()
        assert host.land.read_json(repo.last)["deployment"]["status"] == "rewound"
        git(host.origin, "update-ref", "refs/heads/main", tip, base)
    else:
        host.land.write_json(repo.in_flight, before["accepted_push"])
    restarted = host.land.Landing(repo)
    restarted.reconcile_push(tip)
    after = restarted.result["deployment"]
    assert after["status"] == "pending" and not repo.in_flight.exists()
    assert "verify_base" not in after and after["accepted_push"] == before["accepted_push"]
    if not rewound:
        assert after == before
    assert restarted.admit_deployment(after, topic, topic, False)
    assert after["base"] == base and after["test_receipt"] == str(receipt)


@pytest.mark.parametrize("damage", ["missing cohort", "missing version", "unsupported version"])
def test_cleanup_keeps_corrupt_pending_provenance_even_after_main_includes_tip(tmp_path, monkeypatch, capsys, damage):
    host = Host(tmp_path, monkeypatch)
    topic = host.branch("topic", 1)
    host.close(topic)
    tip = git(topic, "rev-parse", "HEAD")
    landing = host.land.Landing(host.land.Repo(host.main))
    base = git(host.origin, "rev-parse", "main")
    landing.retain_combined_review(base, tip, landing.candidates())
    pending = host.land.read_json(landing.repo.pending_combined_review)
    if damage == "missing cohort":
        pending.pop("cohort")
    elif damage == "missing version":
        pending.pop("version")
    else:
        pending["version"] = 99
    host.land.write_json(landing.repo.pending_combined_review, pending)
    git(topic, "push", "-q", "origin", "HEAD:main")
    landing.release_recovery_refs()
    assert "cohort evidence" in capsys.readouterr().out
    assert host.land.read_json(landing.repo.pending_combined_review) == pending
    assert git(host.main, "rev-parse", host.land.COMBINED_REVIEW_REF) == tip
