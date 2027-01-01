"""fleet-land.py: the last session to close lands the finished work of every session.

Throwaway repos with a local origin; the test runners and the deploy are stubs; git, locks and receipts are real.
"""
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"
LINES = [f"line {i}\n" for i in range(12)]


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout.strip()


class Host:
    """One host: a state dir, an origin, a main checkout and one worktree per session."""

    def __init__(self, tmp, monkeypatch, name="proj", *, fixture_manifest=True):
        self.tmp, self.state = tmp, tmp / "state"
        self.state.mkdir()
        for key, value in {"STEADFASTE_STATE_DIR": self.state, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
                           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_EMAIL": "t@example.com"}.items():
            monkeypatch.setenv(key, str(value))
        # The script runs from a folder of its own, beside stubs of the two test runners.
        self.scripts = tmp / "scripts"
        self.scripts.mkdir()
        (self.scripts / "lib").symlink_to(SCRIPTS / "lib")
        (self.scripts / "fleet-land.py").write_text((SCRIPTS / "fleet-land.py").read_text())
        self.runner("exit 0")
        spec = importlib.util.spec_from_file_location("fleet_land", self.scripts / "fleet-land.py")
        self.land = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.land)
        def expected_manifest(_landing, _updater, path, _tip):
            path.write_text(f"shared.py\t{tmp / 'installed.py'}\n")
            return path

        if fixture_manifest:
            monkeypatch.setattr(self.land.Landing, "snapshot_expected_manifest", expected_manifest)
        self.rrc = self.land._lib("review-receipt-check")
        self.pinned_receipt_lib = self.land._pinned_receipt_lib
        monkeypatch.setattr(self.land, "_pinned_receipt_lib", lambda name, _: self.land._lib(name))
        self.started = []
        monkeypatch.setattr(self.land, "start_run", lambda repo, *flags: self.started.append(flags))

        self.origin, self.main = tmp / "origin.git", tmp / name
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.main)], check=True)
        self.hooks = tmp / "hooks"
        self.hooks.mkdir()
        git(self.main, "config", "core.hooksPath", str(self.hooks))
        git(self.main, "config", "fleet.autoland", "true")
        git(self.main, "remote", "add", "origin", str(self.origin))
        (self.main / "tests").mkdir()                   # one test names shared.py, so changing it is a targeted run
        for name in ("shared", "b", "c", "d"):
            (self.main / "tests" / f"test_{name}.py").write_text(f"def test_{name}(): pass  # {name}.py\n")
        self.commit(self.main, "shared.py", "".join(LINES))
        git(self.main, "push", "-q", "-u", "origin", "main")

    def runner(self, body):
        """Both test runners log how they were called, then run `body` in the merged tree."""
        for name in ("fleet-test.sh", "ci-offload.sh"):
            (self.scripts / name).write_text(f'echo "{name} $*" >> "{self.tmp}/runs"\n{body}\n')

    def runs(self):
        path = self.tmp / "runs"
        return path.read_text().splitlines() if path.exists() else []

    def commit(self, repo, name, text):
        (repo / name).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"change {name}")
        return git(repo, "rev-parse", "HEAD")

    def branch(self, name, line=None, file=None, reviewed=True):
        """A session's worktree with one finished commit."""
        tree = self.tmp / f"wt-{name}"
        git(self.main, "worktree", "add", "-q", "-b", name, str(tree), "origin/main")
        text = "".join([*LINES[:line], f"{name}\n", *LINES[line + 1:]]) if line is not None else f"{name}\n"
        tip = self.commit(tree, file or "shared.py", text)
        if reviewed:
            self.receipt(tree, tip)
        return tree

    def receipt(self, tree, tip):
        base = git(tree, "merge-base", "origin/main", tip)
        (self.state / f".reviewed-{self.main.name}-{tip}.json").write_text(json.dumps(
            {"verdict": "CLEAN", "tip_sha": tip, "base_sha": base,
             "reviewed_blobs": self.rrc.range_blobs(tree, base, tip)}))

    def lock(self, tree, minutes_ago=0):
        beat = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
        path = self.state / f".governance-{Path(tree).name}.json"
        path.write_text(json.dumps({"repo_path": str(tree), "task_id": f"task-{Path(tree).name}",
                                    "started_at": beat, "ttl_seconds": 3600}))
        return path

    def close(self, tree, hold=""):
        return self.land.record(self.land.Repo(tree), "7", "task", hold)

    def run(self):
        self.land.run(self.land.Repo(self.main), if_idle=False)
        return json.loads((self.land.Repo(self.main).last).read_text())

    def on_main(self, tree):
        return subprocess.run(["git", "-C", str(self.origin), "merge-base", "--is-ancestor",
                               git(tree, "rev-parse", "HEAD"), "main"]).returncode == 0


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def _rewriting_push_hook(host, monkeypatch):
    deploy_home = host.tmp / "deployed"
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deploy_home))
    deploy_home.mkdir()
    manifest = deploy_home / "deploy-manifest.tsv"
    old = f"first.py\t{deploy_home / 'first.py'}\n"
    new = f"second.py\t{deploy_home / 'second.py'}\n"
    manifest.write_text(old)
    replacement = deploy_home / "replacement.tsv"
    replacement.write_text(new)
    hook = host.hooks / "pre-push"
    hook.write_text(f'#!/bin/bash\ncp "{replacement}" "{manifest}"\n')
    hook.chmod(0o755)
    return manifest, old, new


def test_deploy_map_snapshot_does_not_fall_back_to_a_different_installation(host, monkeypatch):
    monkeypatch.setenv("HOME", str(host.tmp))
    default = host.tmp / ".steadfaste-fleet"
    selected = host.tmp / "separate-installation"
    default.mkdir()
    selected.mkdir()
    (default / "deploy-manifest.tsv").write_text("other.py\t/default/other.py\n")
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(selected))
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    landing = host.land.Landing(repo)
    tip = git(host.main, "rev-parse", "HEAD")
    absent = Path(landing.snapshot_deploy_manifest(tip)).read_text()
    assert absent == "# No deployed map before this push.\n"
    (selected / "deploy-manifest.tsv").write_text("chosen.py\t/selected/chosen.py\n")
    assert Path(landing.snapshot_deploy_manifest(tip)).read_text() == "chosen.py\t/selected/chosen.py\n"


@pytest.mark.parametrize("fleet_repo", [True, False])
def test_unpushed_attempt_without_a_ready_branch_retains_an_incomplete_fleet_journal(tmp_path, monkeypatch, fleet_repo):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet" if fleet_repo else "proj")
    topic = host.branch("unrecorded", 1)
    landing = host.land.Repo(host.main)
    landing.dir.mkdir(parents=True)
    tip = git(topic, "rev-parse", "HEAD")
    journal = {"repo": str(host.main), "base": git(host.main, "rev-parse", "HEAD"),
               "tip": tip, "branches": ["unrecorded"]}
    host.land.write_json(landing.in_flight, journal)
    result = host.run()
    if fleet_repo:
        assert json.loads(landing.in_flight.read_text()) == journal
        assert "without its deployment map snapshot" in " ".join(result["notes"])
        return
    assert not landing.in_flight.exists()
    assert "did not reach main" in " ".join(result["notes"])
    assert host.land.sweep() == 0 and not host.started


def test_landing_revalidates_review_after_remote_advances_between_selection_and_attempt(host, monkeypatch):
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("topic", file="part-one.txt", reviewed=False)
    middle = git(topic, "rev-parse", "HEAD")
    tip = host.commit(topic, "part-two.txt", "remaining topic changes\n")
    repo = host.land.Repo(host.main)
    review = host.state / f".reviewed-{repo.slug}-{tip}.json"
    review.write_text(json.dumps({"verdict": "CLEAN", "tip_sha": tip, "base_sha": base}))
    host.close(topic)
    landing = host.land.Landing(repo)
    candidates = landing.candidates()
    assert [record["tip"] for record in candidates] == [tip]
    git(topic, "push", "-q", "origin", f"{middle}:refs/heads/main")
    with monkeypatch.context() as guard:
        guard.setattr(host.land.Landing, "merge", lambda *_: pytest.fail("attempt used stale review coverage"))
        assert not landing.attempt(candidates, cohort_base=base)
    assert "no clean review receipt" in landing.result["left_out"]["topic"]
    assert not host.on_main(topic)
    git(topic, "fetch", "-q", "origin", "main")
    host.receipt(topic, tip)
    assert host.run()["landed"] == ["topic"] and host.on_main(topic)


@pytest.mark.parametrize("external_advance", [True, False])
def test_later_push_resolves_the_earlier_pending_deployment(tmp_path, monkeypatch, external_advance):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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



def test_ordinary_acknowledged_push_persists_its_floor_before_rewind_hold(host, monkeypatch):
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")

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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
    (False, True, "rewind"), (False, False, "dirty"),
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")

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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: "")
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: "")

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

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
        return timed(command, limit, lock_fd, **options)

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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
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
    reviewed = []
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
        if name == "review-receipt-check":
            def review_receipt(_state, _slug, tip, base, _repo):
                reviewed.append((base, tip))
                return tmp_path / "review-receipt", ""
            mod.scan_covering = review_receipt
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
    commands = []
    monkeypatch.setattr(host.land, "deployment_command", lambda command, *_, **_guard: commands.append(command) or 0)
    deployment = host.run()["deployment"]
    assert deployment["status"] == "verified"
    assert checks[-1] == (initial, tips[-1])
    assert reviewed == ([(initial, tips[-1])] if review_required else [])
    verify = commands[-1]
    assert [verify[index + 1] for index, arg in enumerate(verify) if arg == "--previous-manifest"] == (
        deployment["previous_manifests"])


def test_pending_deployment_does_not_use_a_stale_remote_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    tip = git(host.main, "rev-parse", "origin/main")
    host.land.write_json(repo.pending_deployment, {"tip": tip, "base": tip, "status": "pending"})

    def fail_fetch(_landing):
        raise host.land.Stop("connection refused")

    monkeypatch.setattr(host.land.Landing, "fetch", fail_fetch)
    monkeypatch.setattr(host.land, "deployment_command",
                        lambda *a, **k: pytest.fail("never deploy or verify from a stale remote ref"))
    result = host.run()
    assert result["deployment"]["status"] == "pending"
    assert "could not refresh origin/main" in " ".join(result["notes"])
    assert git(host.main, "rev-parse", "origin/main") == tip


@pytest.mark.parametrize("remote_has_local_commit", [False, True])
def test_pending_deployment_refreshes_remote_before_judging_local_main(tmp_path, monkeypatch, remote_has_local_commit):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    tracked = git(host.main, "rev-parse", "origin/main")
    candidate = host.commit(host.main, "candidate.txt", "locally present candidate\n")
    if remote_has_local_commit:
        git(host.main, "push", "-q", "origin", "main")
        git(host.main, "update-ref", "refs/remotes/origin/main", tracked)
    host.land.write_json(repo.pending_deployment, {"base": tracked, "tip": candidate, "status": "pending"})
    real_lib = host.land._lib

    def library(name):
        tool = real_lib(name)
        if name == "test-receipt-check":
            tool.scan = lambda *_: (tmp_path / "receipt", "")
        return tool

    calls = []
    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", lambda argv, *a, **k: calls.append(argv) or 0)
    result = host.run()
    if remote_has_local_commit:
        assert git(host.main, "rev-parse", "origin/main") == candidate
        assert result["deployment"]["status"] == "verified" and calls
    else:
        assert result["deployment"]["status"] == "pending" and not calls
        assert "it has commits that are not on origin" in " ".join(result["notes"])


def test_pending_deploy_waits_for_interrupted_push_journal_reconciliation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    host.land.write_json(repo.pending_deployment, {"tip": base, "base": base, "status": "pending"})
    tip = host.commit(host.main, "pushed.txt", "push accepted before interruption\n")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    git(host.main, "push", "-q", "origin", "main")
    host.land.write_json(repo.in_flight, {"tip": tip, "base": base, "previous_manifest": str(snapshot)})
    original_fetch = host.land.Landing.fetch
    attempts = []

    def first_fetch_fails(landing):
        attempts.append(landing)
        if len(attempts) == 1:
            raise host.land.Stop("transient fetch failure")
        return original_fetch(landing)

    monkeypatch.setattr(host.land.Landing, "fetch", first_fetch_fails)
    verification = []

    def deploy_command(command, *args, **_guard):
        assert not repo.in_flight.exists(), "deployment started before the push journal was resolved"
        verification.append(command)
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deploy_command)
    result = host.run()
    assert len(attempts) == 1 and repo.in_flight.is_file()
    assert result["deployment"]["tip"] == base
    assert "push journal" in " ".join(result["notes"])

    recovered = host.run()
    assert not repo.in_flight.exists()
    assert recovered["deployment"]["tip"] == tip
    assert str(snapshot) in recovered["deployment"]["previous_manifests"]
    assert str(snapshot) in verification[-1]


@pytest.mark.parametrize("damage", ["missing field", "unreadable snapshot", "bad checksum", "no recorded checksum"])
def test_accepted_interrupted_fleet_push_keeps_a_journal_with_invalid_snapshot(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    tip = host.commit(host.main, "accepted.txt", "accepted before interruption\n")
    git(host.main, "push", "-q", "origin", "main")
    journal = {"tip": tip, "base": base}
    if damage == "no recorded checksum":
        snapshot = tmp_path / "arbitrary.tsv"
        snapshot.write_text("map with no recorded checksum\n")
        journal["previous_manifest"] = str(snapshot)
    elif damage != "missing field":
        snapshot = Path(host.land.Landing(repo).snapshot_deploy_manifest(tip))
        journal["previous_manifest"] = str(snapshot)
        if damage == "bad checksum":
            snapshot.write_text("changed since the push\n")
        else:
            snapshot.unlink()
            snapshot.mkdir()
    host.land.write_json(repo.in_flight, journal)
    host.land.write_json(repo.unresolved_maps, {"fixture": "retained until accepted push can reconcile"})
    monkeypatch.setattr(host.land.Landing, "deploy", lambda *_: pytest.fail("unverified rollback map"))
    result = host.run()
    assert "snapshot" in " ".join(result["notes"])
    assert json.loads(repo.in_flight.read_text()) == journal
    assert repo.unresolved_maps.is_file()
    assert not repo.pending_deployment.exists()


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("damage", ["changed snapshot", "removed snapshot", "different valid journal", "missing journal"])
def test_push_preserves_original_journal_if_its_snapshot_changes(tmp_path, monkeypatch, damage, accepted):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    topic = host.branch("accepted", file="accepted.txt")
    host.close(topic)
    real_git = host.land.git
    observed_journal = []
    if not accepted:
        hook = host.hooks / "pre-push"
        hook.write_text("#!/bin/bash\nexit 1\n")
        hook.chmod(0o755)

    def mutate_snapshot_after_push(tree, *args, **kwargs):
        result = real_git(tree, *args, **kwargs)
        if args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            assert (result.returncode == 0) is accepted
            journal = json.loads(repo.in_flight.read_text())
            observed_journal.append(dict(journal))
            snapshot = Path(journal["previous_manifest"])
            if damage == "removed snapshot":
                snapshot.unlink()
            elif damage == "changed snapshot":
                snapshot.write_text("changed after origin accepted the push\n")
            elif damage == "different valid journal":
                wrong_tip = journal["base"]
                journal["tip"] = wrong_tip
                journal["previous_manifest"] = host.land.Landing(repo).snapshot_deploy_manifest(wrong_tip)
                host.land.write_json(repo.in_flight, journal)
            else:
                repo.in_flight.unlink()
        return result

    monkeypatch.setattr(host.land, "git", mutate_snapshot_after_push)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    monkeypatch.setattr(host.land.Landing, "deploy", lambda *_: pytest.fail("unverified rollback map"))
    result = host.run()
    assert host.on_main(topic) is accepted
    assert "snapshot" in " ".join(result["notes"])
    assert repo.in_flight.is_file() and not repo.pending_deployment.exists()
    assert json.loads(repo.in_flight.read_text()) == observed_journal[0]


def test_rejected_push_restores_a_missing_journal_before_a_fallible_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    topic = host.branch("rejected", file="rejected.txt")
    host.close(topic)
    hook = host.hooks / "pre-push"
    hook.write_text("#!/bin/bash\nexit 1\n")
    hook.chmod(0o755)
    real_git, real_fetch = host.land.git, host.land.Landing.fetch
    original = []

    def push_loses_journal(tree, *args, **kwargs):
        result = real_git(tree, *args, **kwargs)
        if args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            assert result.returncode
            original.append(json.loads(repo.in_flight.read_text()))
            repo.in_flight.unlink()
        return result

    def fetch_fails_after_push(landing, **kwargs):
        if original:
            raise host.land.Stop("fixture: remote fetch would fail after rejection")
        return real_fetch(landing, **kwargs)

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    with monkeypatch.context() as broken:
        broken.setattr(host.land, "git", push_loses_journal)
        broken.setattr(host.land.Landing, "fetch", fetch_fails_after_push)
        notes = " ".join(host.run()["notes"])
    assert "original range retained" in notes and json.loads(repo.in_flight.read_text()) == original[0]
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    retry = host.run()
    assert retry["deployment"]["restore_base"] == original[0]["base"]
    assert retry["deployment"]["rollback_manifest"] == original[0]["previous_manifest"]
    assert not host.on_main(topic) and not repo.in_flight.exists()




def test_fleet_persists_an_observed_forward_tip_before_an_interrupted_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    verified = git(host.origin, "rev-parse", "main")
    advance = host.commit(host.main, "external.txt", "external advance that will be rewound\n")
    git(host.main, "push", "-q", "origin", "main")
    topic = host.branch("dependent", file="dependent.txt")
    host.close(topic)
    tip = git(topic, "rev-parse", "HEAD")
    repo = host.land.Repo(host.main)
    host.land.write_json(repo.last, {"deployment": {"base": verified, "tip": verified, "status": "verified"}})
    normal_fetch = host.land.Landing.fetch

    def interrupt_after_fetch(landing, **kwargs):
        assert normal_fetch(landing, **kwargs) == advance
        raise KeyboardInterrupt()

    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: pytest.fail("the removed advance should not reach tests"))
    with monkeypatch.context() as interrupted:
        interrupted.setattr(host.land.Landing, "fetch", interrupt_after_fetch)
        with pytest.raises(KeyboardInterrupt):
            host.run()
    assert host.land.read_json(repo.last)["main_floor"]["tip"] == advance
    git(host.origin, "update-ref", "refs/heads/main", verified, advance)
    git(host.main, "fetch", "-q", "origin", "main")
    host.receipt(topic, tip)
    result = host.run()
    assert "rewound or diverged" in result["failed"][tip]
    assert not repo.in_flight.exists() and not host.on_main(topic)
    assert git(host.origin, "rev-parse", "main") == verified


def test_fleet_will_not_push_a_dependent_of_a_verified_tip_missing_from_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.origin, "rev-parse", "main")
    verified = host.commit(host.main, "verified.txt", "previously deployed commit\n")
    git(host.main, "push", "-q", "origin", "main")
    dependent = host.branch("dependent", file="dependent.txt")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    host.land.write_json(repo.last, {"deployment": {"base": base, "tip": verified, "status": "verified"}})
    git(host.origin, "update-ref", "refs/heads/main", base, verified)
    git(host.main, "fetch", "-q", "origin", "main")
    host.receipt(dependent, git(dependent, "rev-parse", "HEAD"))
    host.close(dependent)
    hook = host.hooks / "pre-push"
    invoked = tmp_path / "push-started"
    hook.write_text(f'#!/bin/sh\ntouch "{invoked}"\n')
    hook.chmod(0o755)
    result = host.run()
    assert "is outside current history" in " ".join(result["notes"])
    assert not invoked.exists() and not repo.in_flight.exists()
    assert git(host.origin, "rev-parse", "main") == base and not host.on_main(dependent)


def test_repeated_tip_after_remote_rewind_requires_new_deployment_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    base = git(host.main, "rev-parse", "origin/main")
    topic = host.branch("repeated", file="accepted.txt")
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    original_close = host.land.read_json(repo.record_path("repeated"))
    verification = []
    verified_maps = []
    verification_status = 0
    advance_during_verification = False

    def deploy(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            verification.append(argv)
            expected = Path(argv[argv.index("--expected-manifest") + 1]).read_text()
            prior = [Path(argv[i + 1]).read_text() for i, arg in enumerate(argv) if arg == "--previous-manifest"]
            verified_maps.append((expected, prior))
            if advance_during_verification:
                host.commit(host.main, "remote-drift.txt", "external advance\n")
                git(host.main, "push", "-q", "origin", "main")
            return verification_status
        return 0

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    monkeypatch.setattr(host.land, "deployment_command", deploy)
    assert host.run()["deployment"]["status"] == "verified" and len(verification) == 1

    git(host.origin, "update-ref", "refs/heads/main", base, tip)
    git(host.main, "fetch", "-q", "origin", "main")
    host.land.write_json(repo.record_path("repeated"), original_close)
    held = host.run()
    assert "rewound or diverged" in " ".join(held["notes"])
    assert git(host.origin, "rev-parse", "main") == base
    assert len(verification) == 1
    live, previous_map, hook_map = _rewriting_push_hook(host, monkeypatch)
    host.close(topic)
    verification_status = 7
    result = host.run()["deployment"]
    assert git(host.origin, "rev-parse", "main") == tip and live.read_text() == hook_map
    assert result["status"] == "pending" and result["verification_exit"] == 7
    assert len(verification) == 2
    expected, prior = verified_maps[-1]
    assert len({expected, previous_map, hook_map}) == 3
    assert prior == [previous_map, hook_map]
    verification_status = 0
    advance_during_verification = True
    retry = host.run()
    assert len(verification) == 3 and retry["deployment"]["status"] == "pending"
    assert "verification_exit" not in retry["deployment"]
    assert "origin/main changed before the deployment could be certified" in " ".join(retry["notes"])


@pytest.mark.parametrize("failure", ["remote-advanced", "worktree-remove"])
def test_worktree_cleanup_must_complete_before_certification(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    topic = host.branch("accepted", file="accepted.txt")
    host.close(topic)
    real_git = host.land.git
    verification_completed = False
    advanced = []

    def command(argv, *args, **kwargs):
        nonlocal verification_completed
        if argv[0] == sys.executable:
            verification_completed = True
        return 0

    def git_during_cleanup(tree, *args, **kwargs):
        if verification_completed and not advanced and args[:2] == ("worktree", "remove"):
            if failure == "worktree-remove":
                return subprocess.CompletedProcess(args, 128, "", "fixture worktree cleanup failure")
            successor = host.commit(host.main, "later.txt", "advanced during cleanup\n")
            git(host.main, "push", "-q", "origin", "main")
            advanced.append(successor)
        return real_git(tree, *args, **kwargs)

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    monkeypatch.setattr(host.land, "deployment_command", command)
    monkeypatch.setattr(host.land, "git", git_during_cleanup)
    result = host.run()
    assert host.on_main(topic)
    assert result["deployment"]["status"] == "pending"
    notes = " ".join(result["notes"])
    if failure == "worktree-remove":
        assert "could not remove landing worktree" in notes
        assert "fixture worktree cleanup failure" in notes
        repo = host.land.Repo(host.main)
        journal = repo.dir / "worktree-cleanup.json"
        retained = Path(host.land.read_json(journal)["root"]) / repo.slug
        assert str(retained) in git(host.main, "worktree", "list", "--porcelain")
        assert retained.is_dir()
        monkeypatch.setattr(host.land, "git", real_git)
        assert host.run()["deployment"]["status"] == "verified"
        assert not journal.exists() and not retained.exists()
        assert str(retained) not in git(host.main, "worktree", "list", "--porcelain")
    else:
        assert advanced
        assert "origin/main changed before the deployment could be certified" in notes


def test_failed_candidate_removal_holds_accepted_deployment_until_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    topic = host.branch("accepted", file="accepted.txt")
    host.close(topic)
    real_git = host.land.git
    verification_calls = []

    def fail_candidate_removal(tree, *args, **kwargs):
        if args[:2] == ("worktree", "remove") and Path(args[-1]).parent.name.startswith("fleet-land."):
            return subprocess.CompletedProcess(args, 128, "", "fixture candidate cleanup failure")
        return real_git(tree, *args, **kwargs)

    def deploy(argv, *args, **kwargs):
        verification_calls.append(argv)
        return 0

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    monkeypatch.setattr(host.land, "deployment_command", deploy)
    monkeypatch.setattr(host.land, "git", fail_candidate_removal)
    result = host.run()
    assert host.on_main(topic)
    assert result["deployment"]["status"] == "pending" and not verification_calls
    assert "fixture candidate cleanup failure" in " ".join(result["notes"])
    repo = host.land.Repo(host.main)
    journal = repo.dir / "worktree-cleanup.json"
    path = Path(host.land.read_json(journal)["root"]) / repo.slug
    assert path.is_dir()
    retry = host.run()
    assert retry["deployment"]["status"] == "pending" and not verification_calls
    assert path.is_dir()
    monkeypatch.setattr(host.land, "git", real_git)
    verified = host.run()
    assert verified["deployment"]["status"] == "verified"
    assert not journal.exists() and not path.exists() and verification_calls


def test_worker_killed_after_remote_acceptance_keeps_the_cleanup_obligation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    topic = host.branch("accepted", file="accepted.txt")
    host.close(topic)
    driver = ("import importlib.util,os,signal,sys\n"
              "spec=importlib.util.spec_from_file_location('land',sys.argv[1])\n"
              "land=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(land)\n"
              "real=land.git\n"
              "def cut_after_push(path,*args,**kwargs):\n"
              "    result=real(path,*args,**kwargs)\n"
              "    if args[0]=='push' and not result.returncode: os.kill(os.getpid(),signal.SIGKILL)\n"
              "    return result\n"
              "land.git=cut_after_push\nland.Landing.tests=lambda *args: ''\n"
              "sys.exit(land.run(land.Repo(sys.argv[2]),False))\n")
    worker = subprocess.run([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"), str(host.main)],
                            capture_output=True, timeout=30)
    assert worker.returncode == -signal.SIGKILL, worker.stderr
    repo = host.land.Repo(host.main)
    journal = repo.dir / "worktree-cleanup.json"
    temporary = Path(host.land.read_json(journal)["root"]) / repo.slug
    assert host.on_main(topic) and repo.in_flight.exists() and temporary.is_dir()

    def deploy(command, *args, **kwargs):
        assert host.land.read_json(journal).get("root") != str(temporary.parent)
        assert not temporary.exists()
        assert str(temporary) not in git(host.main, "worktree", "list", "--porcelain")
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deploy)
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    assert not repo.in_flight.exists() and not journal.exists()


def test_rejected_combined_merge_retains_its_pinned_recovery_commit_through_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    _rewriting_push_hook(host, monkeypatch)
    hook = host.hooks / "pre-push"
    with hook.open("a") as script:
        script.write("exit 1\n")
    for name in ("one", "two"):
        host.close(host.branch(name, file=f"{name}.txt"))
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    with pytest.raises(host.land.Stop, match="the push was refused"):
        host.land.Landing(repo).attempt(repo.records())
    rejected = host.land.read_json(repo.unresolved_maps)["rejected_tip"]
    ref = host.land.RECOVERY_REFS + rejected
    assert git(host.main, "for-each-ref", "--contains", rejected, "--format=%(refname)") == ref
    assert not (repo.dir / "worktree-cleanup.json").exists()

    git(host.main, "reflog", "expire", "--expire=now", "--all")
    git(host.main, "gc", "--prune=now")
    assert git(host.main, "rev-parse", ref) == rejected
    hook.unlink()
    hook_map_checked = []

    def command(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            hook_map_checked.append("--verify-all-deployed" in argv)
        return 0

    monkeypatch.setattr(host.land, "deployment_command", command)
    result = host.run()
    assert result["deployment"]["status"] == "verified" and hook_map_checked == [True]
    assert not repo.unresolved_maps.exists()
    assert not git(host.main, "for-each-ref", "--format=%(refname)", host.land.RECOVERY_REFS)


def test_legacy_clone_staging_survives_an_unresolved_guard(host, monkeypatch):
    monkeypatch.setenv("HOME", str(host.tmp))
    deploy_state = host.tmp / ".steadfaste-fleet" / "state"
    deploy_state.mkdir(parents=True)
    (deploy_state / "source-dir").write_text(str(host.main))
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    real_out = host.land.out
    tip = git(host.main, "rev-parse", "HEAD")
    stages = []

    def interrupted_out(tree, *args, **kwargs):
        if args[0] == "clone":
            clone = Path(args[-1])
            clone.mkdir()
            (clone / "in-use").touch()
            stages.append(clone)
            host.land._arm_process_hold(kwargs["lock_fd"])
            raise host.land.Stop("fixture clone guard failure")
        return real_out(tree, *args, **kwargs)

    monkeypatch.setattr(host.land, "out", interrupted_out)
    with (repo.dir / "run.lock").open("a+") as lock:
        with pytest.raises(host.land.Stop, match="fixture clone guard failure"):
            host.land.Landing(repo, lock.fileno()).legacy_recovery_checkout(tip)
        assert host.land._process_hold_pending(lock)
        assert (stages[0] / "in-use").is_file()


@pytest.mark.parametrize("interrupted", [False, True])
def test_pending_accepted_deployment_does_not_let_a_ready_branch_push(tmp_path, monkeypatch, interrupted):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    tip = host.commit(host.main, "accepted.txt", "accepted into main\n")
    git(host.main, "push", "-q", "origin", "main")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    if interrupted:
        host.land.write_json(repo.in_flight, {"base": base, "tip": tip, "previous_manifest": snapshot})
    else:
        host.land.write_json(repo.pending_deployment, {"status": "pending", "base": base, "tip": tip,
                                                       "previous_manifests": [snapshot]})
    queued = host.branch("queued", file="queued.txt")
    host.close(queued)
    has_receipt = False
    real_lib = host.land._lib

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            lib.scan = lambda *_: (tmp_path / "receipt", "") if has_receipt else (None, "fixture has no receipt")
        return lib

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: "")
    blocked = host.run()
    assert "no test receipt" in " ".join(blocked["notes"])
    assert blocked["deployment"]["tip"] == tip and not host.on_main(queued)
    assert not repo.in_flight.exists() and repo.records()
    has_receipt = True
    assert host.run()["deployment"]["status"] == "verified"
    assert not host.on_main(queued) and not repo.pending_deployment.exists()
    host.run()
    assert host.on_main(queued)


def test_reconciled_superseded_push_preserves_receipt_scope_through_the_next_landing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "origin/main")
    tip = host.commit(host.main, "accepted.txt", "accepted before interruption\n")
    successor = host.commit(host.main, "outside.txt", "external successor\n")
    git(host.main, "push", "-q", "origin", "main")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(tip)
    host.land.write_json(repo.in_flight, {"tip": tip, "base": base, "previous_manifest": snapshot})
    with monkeypatch.context() as deferred:
        deferred.setattr(host.land.Landing, "deploy", lambda _: None)
        assert host.run()["deployment"]["status"] == "superseded"
    pending = json.loads(repo.pending_deployment.read_text())
    assert pending["external_successor"] and pending["superseded_by"] == successor

    topic = host.branch("next", file="next.txt")
    host.close(topic)
    landing = host.land.Landing(repo)
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    assert landing.attempt(repo.records())
    following = landing.result["deployment"]
    assert following["external_successor"] and following["base"] == base
    assert following["tip"] == git(topic, "rev-parse", "HEAD")


def _pinned_recovery_scripts(host, *, missing_updater=False):
    scripts = host.main / "ops/scripts"
    scripts.mkdir(parents=True)
    (scripts / "fleet-dogfood.sh").write_text("exit 0\n")
    if not missing_updater:
        (scripts / "fleet-update.sh").write_text("# fleet-pinned-deploy-v1\nexit 0\n")
    (scripts / "manage").mkdir()
    (scripts / "manage/verify-landed.py").write_text("pass\n")
    (scripts / "lib").mkdir()
    shutil.copy(SCRIPTS / "fleet-land.py", scripts)
    shutil.copy(SCRIPTS / "lib/heavy-slot.py", scripts / "lib")
    host.commit(host.main, "recovery-scripts.txt", "fixture\n")
    git(host.main, "push", "origin", "main")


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
    recovered = host.run()["deployment"]
    assert recovered["status"] == "verified" and recovered["test_receipt"] == str(tmp_path / "receipt")
    assert tested_ranges == [(prior_base, current)] and not repo.unresolved_maps.exists()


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
    monkeypatch.setattr(host.land.Landing, "tests", lambda *a: "")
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
        monkeypatch.setattr(host.land.Landing, "candidates",
                            lambda _: pytest.fail("no new landing until restoration verifies"))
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
    assert host.run()["deployment"]["status"] == "verified"
    assert live_map.read_text() == old_map and not repo.unresolved_maps.exists()
    assert checked_deploy_bases == [previous_base if prior_status != "verified" else None, None]


    assert saw_receipt_request == ([] if prior_status == "verified" else [(previous_base, governed)])

@pytest.mark.parametrize("outcome", ["accepted", "rejected", "rewound"])
def test_restore_or_deploy_after_external_advance_requires_the_intervening_receipt(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    verified = git(host.main, "rev-parse", "HEAD")
    if outcome == "rewound":
        verified = host.commit(host.main, "previously-verified.txt", "verified deployment that will be replaced\n")
        git(host.main, "push", "-q", "origin", "main")
        git(host.main, "reset", "--hard", f"{verified}^")
    advanced = host.commit(host.main, "external.txt", "advanced without a deployment receipt\n")
    if outcome == "rewound":
        git(host.main, "push", "-q", f"--force-with-lease=main:{verified}", "origin", "main")
    else:
        git(host.main, "push", "-q", "origin", "main")
    topic = host.branch("candidate", file="candidate.txt")
    attempted = git(topic, "rev-parse", "HEAD")
    snapshot = host.land.Landing(repo).snapshot_deploy_manifest(attempted)
    host.land.write_json(repo.last, {"deployment": {"tip": verified, "base": verified, "status": "verified"}})
    if outcome == "accepted":
        host.close(topic)
    else:
        host.land.write_json(repo.in_flight, {"tip": attempted, "base": advanced, "previous_manifest": snapshot})
    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    receipt = tmp_path / "external-test-receipt"
    real_lib = host.land._lib
    checked = []

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            def scan(_state, _slug, _repo, base, tip, need_full):
                checked.append((base, tip, need_full))
                return (receipt, "") if receipt.exists() else (None, "missing coverage")
            lib.scan = scan
        return lib

    monkeypatch.setattr(host.land, "_lib", library)
    with monkeypatch.context() as before_receipt:
        before_receipt.setattr(host.land, "deployment_command", lambda *a, **k: pytest.fail("deployment needs a receipt"))
        result = host.run()
    if outcome == "rewound":
        assert "is outside current history" in " ".join(result["notes"])
        assert repo.unresolved_maps.exists()
        assert not checked and not host.on_main(topic)
        return
    assert result["deployment"]["status"] == "pending"
    assert "no test receipt" in " ".join(result["notes"])
    receipt.touch()
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: 0)
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    expected_tip = attempted if outcome == "accepted" else advanced
    assert checked == [(verified, expected_tip, True), (verified, expected_tip, True)]
    assert host.on_main(topic) == (outcome == "accepted")


@pytest.mark.parametrize("advance_origin", [False, True, "restricted mapping"])
def test_deployment_verifier_code_is_pinned_when_main_moves_during_dogfood(tmp_path, monkeypatch, advance_origin):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    base = git(host.main, "rev-parse", "HEAD")
    verifier = "ops/scripts/manage/verify-landed.py"
    script = host.main / verifier
    script.parent.mkdir(parents=True)
    observed = tmp_path / "used-verifier"
    tip = host.commit(host.main, verifier, f"from pathlib import Path\nPath({str(observed)!r}).write_text('pinned')\n")
    git(host.main, "push", "origin", "main")
    if advance_origin == "restricted mapping":
        git(host.main, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
    host.land.write_json(repo.pending_deployment, {"base": base, "tip": tip, "status": "pending"})
    real_lib = host.land._lib

    def library(name):
        lib = real_lib(name)
        if name == "test-receipt-check":
            lib.scan = lambda *_: (tmp_path / "receipt", "")
        return lib

    real_command = host.land.deployment_command

    def deploy_command(args, worktree, *extra, **guard):
        if args[0] == "bash":
            assert guard["guard_script"] != host.scripts / "fleet-land.py"
            (host.scripts / "fleet-land.py").write_text("raise SystemExit(91)\n")
            host.commit(host.main, verifier, f"from pathlib import Path\nPath({str(observed)!r}).write_text('newer')\n")
            return 0
        rc = real_command(args, worktree, *extra, **guard)
        if advance_origin:
            git(host.main, "push", "origin", "main")
        return rc

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", deploy_command)
    result = host.run()
    assert result["deployment"]["status"] == ("pending" if advance_origin else "verified")
    if advance_origin:
        assert repo.pending_deployment.is_file()
        assert "origin/main changed" in " ".join(result["notes"])
    assert observed.read_text() == "pinned"
    assert git(host.main, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("push_status", [0, 1])
def test_push_with_external_advances_checks_the_entire_unverified_range(tmp_path, monkeypatch, push_status):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    initial = git(host.main, "rev-parse", "origin/main")
    host.land.write_json(repo.pending_deployment, {"tip": initial, "base": initial, "status": "pending"})
    script_name = "ops/scripts/fleet-dogfood.sh"
    (host.main / script_name).parent.mkdir(parents=True)
    host.commit(host.main, script_name, "exit 2 # old script rejects the new option\n")
    git(host.main, "push", "-q", "origin", "main")
    topic = host.branch("topic", file="topic.txt")
    host.close(topic)
    real_git, real_lib = host.land.git, host.land._lib
    after_push = []
    checks, commands = [], []

    def push_with_successor(tree, *args, **kwargs):
        result = real_git(tree, *args, **kwargs)
        if args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            assert result.returncode == 0
            after_push.append(host.commit(tree, script_name,
                '[[ "$2" == "--deploy-tip=$(git rev-parse HEAD)" ]]\n'))
            git(tree, "push", "-q", "origin", "HEAD:main")
            result.returncode = push_status
        return result

    def library(name):
        mod = real_lib(name)
        if name == "test-receipt-check":
            def test_receipt(_state, _slug, _main, base, tip, required):
                checks.append(("test", base, tip))
                assert required
                return tmp_path / "test-receipt", ""

            mod.touches_always_review = lambda *_: True
            mod.scan = test_receipt
        elif name == "review-receipt-check":
            real_scan = mod.scan_covering

            def review_receipt(_state, _slug, tip, base, repo):
                if tip not in after_push:
                    return real_scan(_state, _slug, tip, base, repo)
                checks.append(("review", base, tip))
                return tmp_path / "review-receipt", ""

            mod.scan_covering = review_receipt
        return mod

    monkeypatch.setattr(host.land.Landing, "tests", lambda *args: "")
    monkeypatch.setattr(host.land, "git", push_with_successor)
    monkeypatch.setattr(host.land, "_lib", library)
    def deploy_command(cmd, worktree, *_, **_guard):
        commands.append(cmd)
        if cmd[0] == "bash":
            return subprocess.run(cmd, cwd=worktree, check=False).returncode
        return 0

    monkeypatch.setattr(host.land, "deployment_command", deploy_command)
    transition = host.land.Landing(repo)
    assert transition.attempt(repo.records())
    deployment = host.run()["deployment"]
    [tip] = after_push
    assert checks == [("test", initial, tip), ("review", initial, tip)]
    assert deployment["status"] == "verified" and deployment["tip"] == tip
    assert f"--deploy-tip={tip}" in commands[0]
    assert commands[-1][commands[-1].index("--tip") + 1] == tip


@pytest.mark.parametrize("operation", ["push", "deploy", "candidate-worktree", "deployment-worktree"])
def test_active_job_keeps_landing_lock_until_its_deadline_after_worker_dies(tmp_path, monkeypatch, operation):
    if operation == "deployment-worktree":
        monkeypatch.setenv("HOME", str(tmp_path))
        host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    else:
        host = Host(tmp_path, monkeypatch)
    landing = host.land.Repo(host.main)
    landing.dir.mkdir(parents=True)
    tip = git(host.main, "rev-parse", "HEAD")
    host.land.write_json(landing.last, {"repo": str(host.main),
                                      "deployment": {"base": tip, "tip": tip, "status": "pending"}})
    pid_file = host.tmp / "deployment-pid"
    if operation == "push":
        host.commit(host.main, "push-test.txt", "work to push\n")
        hook = host.hooks / "pre-push"
        hook.write_text(f'#!/bin/bash\nprintf "%s" "$PPID" > "{pid_file}"\nsleep 20\n')
        hook.chmod(0o755)
    elif operation.endswith("worktree"):
        hook = host.hooks / "post-checkout"
        hook.write_text(f'#!/bin/bash\nprintf "%s" "$PPID" > "{pid_file}"\nsleep 20\n')
        hook.chmod(0o755)
    worker_code = """import fcntl, runpy, sys
from pathlib import Path
land = runpy.run_path(sys.argv[1])
land["GIT_LIMIT_S"].update(push=2.5, worktree=2.5)
child = [sys.executable, "-c", "import os,time,sys; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(20)", sys.argv[3]]
with open(sys.argv[2], "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if sys.argv[4] == "push":
        land["git"](Path.cwd(), "push", "origin", "HEAD:refs/heads/main", lock_fd=lock.fileno())
    elif sys.argv[4].endswith("worktree"):
        repo = land["Repo"](Path.cwd())
        landing = land["Landing"](repo, lock.fileno())
        if sys.argv[4] == "candidate-worktree":
            landing.attempt([])
        else:
            real_lib = land["_lib"]
            def lib(name):
                result = real_lib(name)
                if name == "test-receipt-check":
                    result.scan = lambda *_: ("fixture receipt", "")
                return result
            land["Landing"].deploy.__globals__["_lib"] = lib
            landing.result["deployment"] = landing.previous["deployment"]
            landing.deploy()
    else:
        land["deployment_command"](child, Path.cwd(), 2.5, lock.fileno())
"""
    worker = subprocess.Popen([sys.executable, "-c", worker_code, str(host.scripts / "fleet-land.py"),
                               str(landing.dir / "run.lock"), str(pid_file), operation], cwd=host.main)
    child = None
    try:
        stop = time.monotonic() + 5
        while time.monotonic() < stop:
            if pid_file.is_file() and (pid := pid_file.read_text().strip()):
                child = int(pid)
                break
            time.sleep(0.02)
        assert child
        worker.kill()
        worker.wait(timeout=5)
        assert host.land.landing_running(landing)
        assert host.land.sweep() == 0 and not host.started

        stop = time.monotonic() + 7
        while host.land.landing_running(landing) and time.monotonic() < stop:
            time.sleep(0.02)
        assert not host.land.landing_running(landing)
        assert host.land.sweep() == 0 and host.started == [("--if-idle",)]
        child = None
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
        if child:
            try:
                os.killpg(child, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("new_session", [False, True])
def test_streamed_deployment_cannot_succeed_with_a_live_background_child(host, new_session):
    pid_file = host.tmp / "background-pid"
    command = [sys.executable, "-c", "import subprocess, sys, time; from pathlib import Path; "
               f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
               f"start_new_session={new_session!r}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
               "Path(sys.argv[1]).write_text(str(child.pid))", str(pid_file)]
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            host.land.deployment_command(command, host.main, 1)
    finally:
        child = int(pid_file.read_text())
        procs = host.land._lib("heavy-slot")._proc_table()
        assert procs is not None
        alive = any(pid == child and not zombie for pid, _, _, zombie in procs)
        if alive:
            os.kill(child, signal.SIGKILL)
    assert not alive



def test_admission_uses_pinned_receipt_checker_and_policy_before_deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    _pinned_recovery_scripts(host)
    admitted_lib = host.main / "ops/scripts/lib"
    for name in ("test-receipt-check.py", "test-select.py", "review-receipt-check.py"):
        shutil.copy(SCRIPTS / "lib" / name, admitted_lib)
    (admitted_lib / "always-review-paths.txt").write_text("protected.txt\n")
    base = host.commit(host.main, ".gitignore", "__pycache__/\n")
    tip = host.commit(host.main, "protected.txt", "must carry a full test receipt\n")
    git(host.main, "push", "-q", "origin", "main")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    host.land.write_json(repo.pending_deployment, {"base": base, "tip": tip, "status": "pending"})
    live_lib = host.scripts / "lib"
    live_lib.unlink()
    live_lib.mkdir()
    shutil.copy(SCRIPTS / "lib/heavy-slot.py", live_lib)
    (live_lib / "test-receipt-check.py").write_text(
        "def touches_always_review(*args): return False\n"
        "def scan(*args): return 'forged-receipt', ''\n")
    (live_lib / "always-review-paths.txt").write_text("# live policy removed\n")
    monkeypatch.setattr(host.land, "_pinned_receipt_lib", host.pinned_receipt_lib)
    monkeypatch.setattr(host.land, "deployment_command", lambda *a, **k: pytest.fail("deployment needs full evidence"))
    result = host.run()
    assert result["deployment"]["status"] == "pending"
    assert "no test receipt" in " ".join(result["notes"])
    assert "test_receipt" not in result["deployment"]


@pytest.mark.parametrize("map_result", ["generated", "empty", "failed"])
def test_ordinary_deploy_requires_the_map_from_its_pinned_updater(tmp_path, monkeypatch, map_result):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet", fixture_manifest=False)
    _pinned_recovery_scripts(host)
    expected = f"shared.py\t{tmp_path / 'installed.py'}\n"
    result = {"generated": f"printf '%s\\n' '{expected.rstrip()}'",
              "empty": "exit 0", "failed": "exit 12"}[map_result]
    script = ('[[ "$#" == 2 && "$2" == --print-deploy-map ]] || exit 10\n'
              '[[ "$1" == "--pinned-tip=$(git -C "$(dirname "$0")" rev-parse HEAD)" ]] || exit 11\n'
              '[[ "$FLEET_REPO" == "$PWD" ]] || exit 13\n' + result + "\n")
    base = git(host.main, "rev-parse", "HEAD")
    tip = host.commit(host.main, "ops/scripts/fleet-update.sh", script)
    git(host.main, "push", "-q", "origin", "main")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    host.land.write_json(repo.pending_deployment, {"base": base, "tip": tip, "status": "pending"})
    real_lib = host.land._lib

    def library(name):
        tool = real_lib(name)
        if name == "test-receipt-check":
            tool.scan = lambda *_: (tmp_path / "receipt", "")
        return tool

    maps = []

    def deploy(argv, *args, **kwargs):
        assert map_result == "generated"
        if "--expected-manifest" in argv:
            maps.append(Path(argv[argv.index("--expected-manifest") + 1]).read_text())
        return 0

    monkeypatch.setattr(host.land, "_lib", library)
    monkeypatch.setattr(host.land, "deployment_command", deploy)
    result = host.run()
    if map_result == "generated":
        assert result["deployment"]["status"] == "verified" and maps == [expected]
    else:
        assert result["deployment"]["status"] == "pending" and not maps
        assert "could not establish its deployment map" in " ".join(result["notes"])


def test_noisy_deployment_stops_even_when_the_output_consumer_never_reads(host):
    pid_file = host.tmp / "noisy-worker.pid"
    code = ("import os, sys\nfrom pathlib import Path\nPath(sys.argv[1]).write_text(str(os.getpid()))\n"
            "while True:\n    os.write(1, b'x' * 65536)\n")
    guard = [sys.executable, str(host.scripts / "fleet-land.py"), "_guard", "1", "stream",
             sys.executable, "-c", code, str(pid_file)]
    with subprocess.Popen(guard, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=host.main) as process:
        try:
            assert process.wait(timeout=5) == 124
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            child = int(pid_file.read_text())
            rows = host.land._lib("heavy-slot")._proc_table()
            assert rows is not None
            alive = any(pid == child and not zombie for pid, _, _, zombie in rows)
            if alive:
                os.kill(child, signal.SIGKILL)
    assert not alive


def test_captured_output_writer_error_fails_and_stops_the_job(host):
    pid_file = host.tmp / "writer-error-worker.pid"
    child = ("import os,sys,time\nfrom pathlib import Path\nPath(sys.argv[1]).write_text(str(os.getpid()))\n"
             "print('output that must be delivered', flush=True)\ntime.sleep(60)\n")
    driver = ("import errno,importlib.util,os,sys\n"
              "spec=importlib.util.spec_from_file_location('land_guard',sys.argv[1])\n"
              "module=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
              "real_write=os.write\n"
              "def fixture_write(fd,data):\n"
              "    if fd == 1:\n        raise OSError(errno.EIO,'fixture output failure')\n"
              "    return real_write(fd,data)\n"
              "os.write=fixture_write\n"
              "sys.exit(module._guard_command([sys.executable,'-c',sys.argv[2],sys.argv[3]],3,True))\n")
    result = subprocess.run([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"), child, str(pid_file)],
                            capture_output=True, cwd=host.main, timeout=8)
    assert result.returncode == 125
    pid = int(pid_file.read_text())
    rows = host.land._lib("heavy-slot")._proc_table()
    assert rows is not None
    alive = any(p == pid and not zombie for p, _, _, zombie in rows)
    if alive:
        os.kill(pid, signal.SIGKILL)
    assert not alive


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin orphan ambiguity is distinct from Linux subreaping")
@pytest.mark.parametrize("orphan", [
    "marked", "scrubbed", "identity-unavailable", "owner-unavailable", "lost-lineage", "identified-service",
])
def test_darwin_guard_accounts_for_an_orphan_whose_parent_already_exited(host, orphan):
    ready = host.tmp / "orphan-ready"
    lock_file = host.tmp / "run.lock"
    late_child = host.tmp / "late-orphan"
    late_spawn = host.tmp / "observed-orphan"
    child = ("import os,sys\n"
             "if os.fork(): os._exit(0)\nif os.fork(): os._exit(0)\nos.setsid()\n"
             "fd=os.open(os.devnull,os.O_WRONLY)\nos.dup2(fd,1)\nos.dup2(fd,2)\nos.close(fd)\n"
             "code='import os,sys,time\\nfrom pathlib import Path\\n'\n"
             "code+='Path(sys.argv[1]).write_text(str(os.getpid()))\\n'\n"
             "code+='if sys.argv[2]==\"lost-lineage\":\\n'\n"
             "code+='    while not Path(sys.argv[3]).exists(): time.sleep(0.01)\\n'\n"
             "code+='    if os.fork(): os._exit(0)\\n    os.setsid()\\n'\n"
             "code+='    Path(sys.argv[4]).write_text(str(os.getpid()))\\n'\n"
             "code+='time.sleep(30)\\n'\n"
             "env={} if sys.argv[2] in ('scrubbed','lost-lineage','identified-service') else os.environ\n"
             "os.execve(sys.executable,[sys.executable,'-c',code,*sys.argv[1:]],env)\n")
    driver = ("import importlib.util,sys,time\nfrom pathlib import Path\n"
              "spec=importlib.util.spec_from_file_location('land_guard',sys.argv[1])\n"
              "module=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
              "load=module._lib\nready=Path(sys.argv[3])\nmode=sys.argv[4]\n"
              "def library(name):\n"
              "    proc=load(name)\n    census=proc._proc_table\n    first=True\n"
              "    def delayed():\n        nonlocal first\n"
              "        if not first:\n            for _ in range(50):\n"
              "                if ready.is_file(): break\n                time.sleep(0.02)\n"
              "        first=False\n        return census()\n"
              "    proc._proc_table=delayed\n    return proc\n"
              "module._lib=library\n"
              "if mode in ('identity-unavailable','owner-unavailable'):\n"
              "    identity,same_user=module._darwin_process_identity()\n"
              "    def unavailable(pid):\n"
              "        if ready.is_file() and str(pid)==ready.read_text(): return None\n"
              "        return (identity if mode=='identity-unavailable' else same_user)(pid)\n"
              "    identity_lookup = (unavailable,same_user) if mode=='identity-unavailable' else (identity,unavailable)\n"
              "    module._darwin_process_identity=lambda: identity_lookup\n"
              "if mode=='lost-lineage':\n"
              "    classify=module._darwin_ambiguous_orphans\n"
              "    observed,late=map(Path,sys.argv[5:7])\n"
              "    def initial_only(*args):\n"
              "        if observed.exists(): return set()\n"
              "        uncertain=classify(*args)\n"
              "        if uncertain:\n"
              "            observed.touch()\n            for _ in range(50):\n"
              "                if late.exists(): break\n                time.sleep(0.01)\n"
              "        return uncertain\n"
              "    module._darwin_ambiguous_orphans=initial_only\n"
              "if mode=='identified-service':\n"
              "    calls=0\n"
              "    def services():\n"
              "        global calls\n        calls+=1\n"
              "        return {int(ready.read_text())} if calls>1 else set()\n"
              "    module._darwin_launchd_jobs=services\n"
              "sys.exit(module._guard_command([sys.executable,'-c',*sys.argv[2:-1]],0.4,False,int(sys.argv[-1])))\n")
    with lock_file.open("a+") as lock:
        host.land._arm_process_hold(lock.fileno())
        result = subprocess.run([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"),
                                 child, str(ready), orphan, str(late_spawn), str(late_child), str(lock.fileno())],
                                pass_fds=(lock.fileno(),), capture_output=True, cwd=host.main, timeout=8)
        pid = int((late_child if orphan == "lost-lineage" else ready).read_text())
        try:
            expected = {"marked": 124, "identified-service": 0}.get(orphan, 125)
            assert result.returncode == expected, result.stdout + result.stderr
            rows = host.land._lib("heavy-slot")._proc_table()
            assert rows is not None
            assert any(p == pid and not zombie for p, _, _, zombie in rows) == (orphan != "marked")
            assert host.land._process_hold_pending(lock) == (orphan not in {"marked", "identified-service"})
        finally:
            if orphan != "marked":
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_darwin_guard_distinguishes_launchd_services_from_reparented_orphans(host, monkeypatch):
    # Both processes appear to have launchd as their original parent after exec.
    identities = {123: (105, 1), 124: (106, 1)}
    rows = [(123, 1, 123, False), (124, 1, 124, False)]

    def listed_jobs(command, **kwargs):
        assert command == ["/bin/launchctl", "list"]
        return "PID\tStatus\tLabel\n-\t0\tfleet.inactive\n123\t0\tfleet.external\n"

    monkeypatch.setattr(host.land.subprocess, "check_output", listed_jobs)
    known = set()
    unrelated = host.land._darwin_ambiguous_orphans(
        rows, (identities.get, lambda _: True), lambda _: False, known, {100}, set(), lambda _: True, set(), set())
    assert unrelated == {124}
    assert not known


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin marker isolation is distinct from Linux subreaping")
@pytest.mark.parametrize("launch_before_guard", [True, False])
def test_darwin_guard_leaves_an_unrelated_orphan_alone(host, launch_before_guard):
    ready = host.tmp / "guarded-job-started"
    unrelated = host.tmp / "unrelated-orphan-pid"
    job = ("import sys,time\nfrom pathlib import Path\nPath(sys.argv[1]).touch()\ntime.sleep(1.3)\n")
    foreign = ("import os,sys,time\nfrom pathlib import Path\n"
               "ready=Path(sys.argv[1])\n"
               "for _ in range(100):\n    if ready.exists(): break\n    time.sleep(0.02)\n"
               "if not ready.exists(): sys.exit(1)\n"
               "time.sleep(0.45)\n"
               "if os.fork(): os._exit(0)\nos.setsid()\n"
               "Path(sys.argv[2]).write_text(str(os.getpid()))\ntime.sleep(float(sys.argv[3]))\n")
    argv = [sys.executable, str(host.scripts / "fleet-land.py"), "_guard", "2", "stream",
            sys.executable, "-c", job, str(ready)]
    launcher_argv = [sys.executable, "-c", foreign, str(ready), str(unrelated), "15" if launch_before_guard else "0.2"]
    try:
        if launch_before_guard:
            with subprocess.Popen(launcher_argv, cwd=host.main, stdout=subprocess.DEVNULL) as launcher:
                result = subprocess.run(argv, cwd=host.main, timeout=5)
                assert launcher.wait(timeout=3) == 0 and result.returncode == 0
        else:
            with subprocess.Popen(argv, cwd=host.main) as guard:
                for _ in range(100):
                    if ready.exists():
                        break
                    time.sleep(0.01)
                assert ready.exists()
                subprocess.run(launcher_argv, cwd=host.main, check=True, timeout=3)
                assert guard.wait(timeout=5) == 0
        pid = int(unrelated.read_text())
        rows = host.land._lib("heavy-slot")._proc_table()
        assert any(p == pid and not zombie for p, _, _, zombie in rows) == launch_before_guard
    finally:
        if unrelated.is_file():
            try:
                os.kill(int(unrelated.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_landing_holds_after_repeated_job_cleanup_failure(host, monkeypatch):
    pid_file = host.tmp / "stuck-worker.pid"
    late_child = host.tmp / "late-child.pid"
    spawn = host.tmp / "spawn-child"
    child = ("import os,sys,time\nfrom pathlib import Path\n"
             "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
             "for _ in range(300):\n"
             "    if Path(sys.argv[2]).exists(): break\n    time.sleep(0.02)\n"
             "if os.fork(): os._exit(0)\n"
             "os.setsid()\n"
             "fd=os.open(os.devnull,os.O_WRONLY)\nos.dup2(fd,1)\nos.dup2(fd,2)\nos.close(fd)\n"
             "Path(sys.argv[3]).write_text(str(os.getpid()))\ntime.sleep(30)\n")
    driver = ("import importlib.util,sys\n"
              "spec=importlib.util.spec_from_file_location('land_guard',sys.argv[1])\n"
              "module=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
              "load=module._lib\n"
              "def library(name):\n"
              "    proc=load(name)\n    proc._stop_tree=lambda *args,**kwargs: False\n    return proc\n"
              "module._lib=library\n"
              "sys.exit(module._guard_command([sys.executable,'-c',*sys.argv[2:-1]],0.5,False,int(sys.argv[-1])))\n")
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True, exist_ok=True)
    with (repo.dir / "run.lock").open("a+") as lock:
        host.land._arm_process_hold(lock.fileno())
        try:
            result = subprocess.run([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"),
                                     child, str(pid_file), str(spawn), str(late_child), str(lock.fileno())],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    pass_fds=(lock.fileno(),), cwd=host.main, timeout=6)
            assert result.returncode == 125
            assert host.land._process_hold_pending(lock)
            spawn.touch()
            for _ in range(50):
                if late_child.exists():
                    break
                time.sleep(0.02)
            assert late_child.exists()
            pid = int(pid_file.read_text())
            rows = host.land._lib("heavy-slot")._proc_table()
            assert not any(p == pid and not zombie for p, _, _, zombie in rows)
            assert host.land.run(repo, False) == 0
            assert host.land._process_hold_pending(lock)
            assert not repo.last.exists()
        finally:
            for path in (late_child, pid_file):
                if path.is_file():
                    try:
                        os.kill(int(path.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        monkeypatch.setattr(host.land, "_boot_identity", lambda: "next-boot")
        assert not host.land._process_hold_pending(lock)


def test_landing_can_retry_after_a_missing_guarded_executable(host):
    lock_path = host.tmp / "run.lock"
    with lock_path.open("a+") as lock:
        missing = host.land._timed_command([str(host.tmp / "missing-executable")], 5, lock.fileno(), capture=True)
        assert missing.returncode == 125
        assert not host.land._process_hold_pending(lock)
        retry = host.land._timed_command([sys.executable, "-c", "print('retry passed')"], 5, lock.fileno(),
                                         capture=True)
        assert retry.returncode == 0 and retry.stdout.strip() == "retry passed"
        assert not host.land._process_hold_pending(lock)


def test_landing_can_retry_after_outer_guard_launch_fails(host):
    with (host.tmp / "run.lock").open("a+") as lock:
        command = [sys.executable, "-c", "print('retry passed')"]
        with pytest.raises(host.land.Stop, match="could not start the landing guard"):
            host.land._timed_command(command, 5, lock.fileno(), capture=True, cwd=host.tmp / "missing")
        assert not host.land._process_hold_pending(lock)
        retry = host.land._timed_command(command, 5, lock.fileno(), capture=True)
        assert retry.returncode == 0 and retry.stdout.strip() == "retry passed"


def test_landing_guard_crash_retains_the_hold_armed_by_the_caller(host):
    ready = host.tmp / "guard-and-child"
    lock_path = host.tmp / "run.lock"
    child = ("import os,sys,time\nfrom pathlib import Path\n"
             "Path(sys.argv[1]).write_text(f'{os.getppid()} {os.getpid()}')\ntime.sleep(30)\n")
    driver = ("import importlib.util,sys\n"
              "spec=importlib.util.spec_from_file_location('land_guard',sys.argv[1])\n"
              "module=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
              "with open(sys.argv[4],'a+') as lock:\n"
              "    try:\n"
              "        module._timed_command([sys.executable,'-c',*sys.argv[2:4]],15,lock.fileno())\n"
              "    except module.Stop as exc:\n        print(exc)\n    else:\n        sys.exit(1)\n")
    pid = None
    with subprocess.Popen([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"),
                           child, str(ready), str(lock_path)], cwd=host.main, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as caller:
        try:
            for _ in range(200):
                if ready.exists() and len(parts := ready.read_text().split()) == 2:
                    break
                time.sleep(0.02)
            else:
                pytest.fail("guarded process did not launch")
            guard, pid = map(int, parts)
            os.kill(guard, signal.SIGKILL)
            assert caller.wait(timeout=5) == 0
            assert "landing recovery held" in caller.stdout.read()
            with lock_path.open("a+") as lock:
                assert host.land._process_hold_pending(lock)
            assert any(p == pid and not zombie for p, _, _, zombie in host.land._lib("heavy-slot")._proc_table())
        finally:
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


@pytest.mark.parametrize("before_push", [True, False])
def test_landing_records_exact_deployment_evidence_and_sweep_retries_pending(tmp_path, monkeypatch, before_push):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    scripts = host.main / "ops" / "scripts"
    (scripts / "manage").mkdir(parents=True)
    (scripts / "lib").mkdir()
    shutil.copy(SCRIPTS / "fleet-land.py", scripts)
    shutil.copy(SCRIPTS / "lib/heavy-slot.py", scripts / "lib")
    stalled = tmp_path / "deployment-stalls"
    (scripts / "fleet-update.sh").write_text(
        f'# fleet-pinned-deploy-v1\nif [[ -e "{stalled}" ]]; then sleep 10; fi\nexit 0\n')
    (scripts / "fleet-dogfood.sh").write_text(
        f'#!/bin/bash\n[[ "$1" == "--authorize-only" ]] && exit 0\n'
        f'if [[ -e "{stalled}" ]]; then sleep 10; fi\ngit merge --ff-only origin/main\n')
    (scripts / "manage" / "verify-landed.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        f"Path({str(tmp_path / 'verified-args')!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"raise SystemExit(0 if Path({str(tmp_path / 'verification-passes')!r}).is_file() else 2)\n")
    git(host.main, "add", "--all")
    git(host.main, "commit", "-qm", "landing fixture")
    git(host.main, "push", "-q", "origin", "main")
    base = git(host.main, "rev-parse", "HEAD")
    topic = host.branch("one", 1)
    expected_tip = git(topic, "rev-parse", "HEAD")
    test_receipt = host.state / "tested-candidate.json"
    test_receipt.write_text("{}")
    real_lib = host.land._lib

    def lib(name):
        if name != "test-receipt-check":
            return real_lib(name)
        receipt_tool = real_lib(name)

        def scan(_state, _slug, repo, base_arg, tip_arg, need_full):
            assert base_arg == base
            assert git(repo, "rev-parse", tip_arg) == expected_tip
            return test_receipt, "fixture test receipt"

        receipt_tool.scan = scan
        return receipt_tool

    monkeypatch.setattr(host.land, "_lib", lib)
    host.close(topic)
    live_map, old_map, new_map = _rewriting_push_hook(host, monkeypatch)
    real_git = host.land.git

    def interrupt_after_push(repo, *args, **kwargs):
        if before_push and args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            raise SystemExit("interrupted before the push")
        result = real_git(repo, *args, **kwargs)
        if args[:2] == ("push", "origin") and args[2].endswith(":refs/heads/main"):
            assert result.returncode == 0
            raise SystemExit("interrupted after the remote accepted the push")
        return result

    with monkeypatch.context() as patcher:
        patcher.setattr(host.land, "git", interrupt_after_push)
        with pytest.raises(SystemExit, match="interrupted"):
            host.run()
    landing_repo = host.land.Repo(host.main)
    assert host.on_main(topic) is not before_push
    in_flight = json.loads(landing_repo.in_flight.read_text())
    assert in_flight["tip"] == expected_tip
    snapshot = Path(in_flight["previous_manifest"])
    assert snapshot.read_text() == old_map
    assert live_map.read_text() == (old_map if before_push else new_map)
    assert host.land.sweep() == 0
    assert host.started[-1] == ("--if-idle",)
    stalled.touch()
    with monkeypatch.context() as patcher:
        patcher.setattr(host.land, "DEPLOY_LIMIT_S", 0.2)
        result = host.run()
    assert result["deployment"]["status"] == "pending"
    assert "deployment could not complete" in " ".join(result["notes"])
    stalled.unlink()
    assert host.land.sweep() == 0
    if before_push:
        waiting = host.run()["deployment"]
        assert waiting["tip"] == base and waiting["status"] == "pending"
        assert not host.on_main(topic)
        verification_passes = tmp_path / "verification-passes"
        verification_passes.touch()
        assert host.run()["deployment"]["status"] == "verified"
        assert not host.on_main(topic)
        verification_passes.unlink()
        assert not host.run()["landed"]
        assert not host.on_main(topic)
        host.close(topic)
    result = host.run()
    assert not landing_repo.in_flight.exists()
    assert result["landed"] == ["one"]
    move = result["deployment"]["accepted_push"]["checkout_update"]
    assert move["before"] == base and move["tip"] == expected_tip
    assert host.land.Landing(landing_repo).owns_checkout_update(move, expected_tip)
    expected = {"base": base, "tip": expected_tip, "status": "pending",
                "accepted_push": {**in_flight, "accepted": True, "checkout_update": move},
                "test_receipt": str(test_receipt), "verification_exit": 2,
                "previous_manifests": [str(snapshot), host.land.Landing(landing_repo).snapshot_deploy_manifest(expected_tip)]}
    assert result["deployment"] == expected
    argv = json.loads((tmp_path / "verified-args").read_text())
    assert argv[:-1] == ["--repo", str(host.main), "--base", base, "--tip", expected_tip,
                         "--receipt-dir", str(host.state), "--previous-manifest", str(snapshot),
                         "--previous-manifest", expected["previous_manifests"][1],
                         "--require-deploy-map", "--expected-manifest"]
    assert Path(argv[-1]).name == "expected-map.tsv"
    assert snapshot.read_text() == old_map and live_map.read_text() == new_map
    (tmp_path / "verification-passes").touch()
    assert host.land.sweep() == 0
    assert host.started[-1] == ("--if-idle",)
    result = host.run()
    assert result["deployment"]["status"] == "verified"
    assert not landing_repo.pending_deployment.exists()
    assert result["deployment"]["verification_exit"] == 0
    receipt = host.land.Repo(host.main).dir / f"deployment-{expected_tip}.json"
    assert json.loads(receipt.read_text())["test_receipt"] == str(test_receipt)


def test_the_last_session_lands_the_work_of_both(host):
    one, two = host.branch("one", 1), host.branch("two", 10)
    peer = host.lock(two)
    said = host.close(one)
    assert "task-wt-two" in said and "Do not wait" in said and host.started == []
    peer.unlink()
    assert "you are the last session" in host.close(two) and host.started == [()]
    result = host.run()
    assert result["landed"] == ["one", "two"] and result["left_out"] == {}
    assert host.on_main(one) and host.on_main(two)
    assert host.runs() == ["fleet-test.sh "]                        # one test run for both
    assert git(host.main, "rev-parse", "HEAD") == git(host.origin, "rev-parse", "main")
    assert len(git(host.main, "worktree", "list").splitlines()) == 3  # its own worktree is gone, theirs are not
    assert host.land.Repo(host.main).records() == []


def test_only_the_closed_commit_lands(host):
    one = host.branch("one", 1)
    host.close(one)
    host.commit(one, "later.py", "not reviewed\n")
    (one / "shared.py").write_text("half-written\n")
    host.run()
    assert "later.py" not in git(host.origin, "ls-tree", "--name-only", "main").split()
    assert (one / "shared.py").read_text() == "half-written\n"


def test_a_conflict_leaves_out_that_branch_only(host):
    one, clash = host.branch("one", 1), host.branch("clash", 1)
    two = host.branch("two", file="two.py")
    for tree in (one, clash, two):
        host.close(tree)
    result = host.run()
    assert result["landed"] == ["one", "two"] and "shared.py" in result["left_out"]["clash"]
    assert not host.on_main(clash)


def test_conflict_fallback_does_not_retry_a_candidate_held_for_standalone_failure(host, monkeypatch):
    first = host.branch("first", line=2)
    conflicting = host.branch("conflicting", line=2)
    first_tip = git(first, "rev-parse", "HEAD")
    other_tip = git(conflicting, "rev-parse", "HEAD")
    host.close(first)
    host.close(conflicting)
    repo = host.land.Repo(host.main)
    checks = []

    def test_attempt(_landing, checkout, _base):
        tip = git(checkout, "rev-parse", "HEAD")
        checks.append(tip)
        if checks == [first_tip]:
            (host.state / f".reviewed-{repo.slug}-{other_tip}.json").unlink()
            return "standalone candidate failed tests"
        return ""

    monkeypatch.setattr(host.land.Landing, "tests", test_attempt)
    result = host.run()
    assert checks == [first_tip]
    assert result["failed"][first_tip] == "standalone candidate failed tests"
    assert not host.on_main(first)
    host.close(first)
    assert host.run()["landed"] == ["first"]
    assert checks == [first_tip, first_tip] and host.on_main(first)


def test_a_failed_conflict_abort_stops_landing_before_the_next_candidate(host, monkeypatch):
    first = host.branch("first", 1)
    clash = host.branch("clash", 1)
    next_branch = host.branch("next", file="next.py")
    for tree in (first, clash, next_branch):
        host.close(tree)
    real_git = host.land.git

    def abort_fails(tree, *args, **kwargs):
        if args == ("merge", "--abort"):
            return subprocess.CompletedProcess(args, 1, "", "fixture: cannot restore the index")
        if args[:2] == ("merge", "-m") and "Merge next " in args[2]:
            pytest.fail("the next candidate cannot merge after a failed abort")
        return real_git(tree, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", abort_fails)
    result = host.run()
    assert "could not restore the landing checkout" in " ".join(result["notes"])
    assert not host.on_main(first) and not host.runs()


@pytest.mark.parametrize("how", ["no receipt", "held", "rewritten", "off"])
def test_work_that_is_not_ready_never_lands(host, how):
    one = host.branch("one", 1, reviewed=how != "no receipt")
    if how == "off":
        git(host.main, "config", "fleet.autoland", "false")
    host.close(one)
    if how == "held":
        assert "held back" in host.close(one, hold="waits for the operator")
    if how == "rewritten":
        git(one, "commit", "-q", "--amend", "-m", "other")
    host.land.run(host.land.Repo(host.main), if_idle=False)
    assert git(host.origin, "rev-list", "--count", "main") == "1" and host.runs() == []


def test_one_failing_branch_does_not_hold_the_others(host):
    good, bad = host.branch("good", file="good.py"), host.branch("bad", file="bad.py")
    host.runner("test ! -e bad.py")
    host.close(good), host.close(bad)
    result = host.run()
    assert result["landed"] == ["good"] and "tests fail" in result["left_out"]["bad"]
    before = len(host.runs())
    host.run()
    assert len(host.runs()) == before                               # not tried again until it changes
    git(bad, "rm", "-q", "bad.py")
    host.receipt(bad, host.commit(bad, "fixed.py", "ok\n"))
    host.close(bad)
    assert host.run()["landed"] == ["bad"]


@pytest.mark.parametrize("drift", ["head", "worktree"])
def test_landing_refuses_drift_after_successful_tests(host, drift):
    topic = host.branch("one", 1)
    host.close(topic)
    original = git(host.origin, "rev-parse", "main")
    edit = 'printf "changed during the tests\n" > shared.py'
    host.runner(edit + ('\ngit add -- shared.py && git commit -qm "rewrite test candidate"' if drift == "head" else ""))
    result = host.run()
    assert "landing checkout changed while testing" in " ".join(result["notes"])
    assert not result["landed"] and git(host.origin, "rev-parse", "main") == original


@pytest.mark.parametrize("fleet_repo", [False, True])
def test_push_does_not_reintroduce_a_concurrently_rewound_main(tmp_path, monkeypatch, fleet_repo):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet" if fleet_repo else "ordinary")
    _pinned_recovery_scripts(host)
    rewind = git(host.origin, "rev-parse", "main")
    tested_base = host.commit(host.main, "new-base.txt", "upstream work before the rewind\n")
    git(host.main, "push", "-q", "origin", "main")
    topic = host.branch("one", file="topic.txt")
    host.close(topic)
    calls = []

    def tests(_landing, _checkout, base):
        calls.append(base)
        git(host.origin, "update-ref", "refs/heads/main", rewind, tested_base)
        return ""

    repo = host.land.Repo(host.main)
    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "tests", tests)
        first = host.run()
    assert calls == [tested_base]
    assert git(host.origin, "rev-parse", "main") == rewind
    assert not host.on_main(topic) and not repo.pending_deployment.exists()
    if fleet_repo:
        journal = host.land.read_json(repo.in_flight)
        assert journal["base"] == tested_base
        snapshot = journal["previous_manifest"]
        assert Path(snapshot).is_file()
        assert not repo.unresolved_maps.exists()
        retried = host.run()
        assert not repo.in_flight.exists()
        unresolved = host.land.read_json(repo.unresolved_maps)
        assert unresolved["restore_base"] == tested_base
        assert unresolved["rollback_manifest"] == snapshot
        assert "is not in current main" in " ".join(retried["notes"])
        assert not host.runs() and not host.on_main(topic)
        assert git(host.origin, "rev-parse", "main") == rewind
    else:
        tip = git(topic, "rev-parse", "HEAD")
        assert "rewound or diverged" in first["failed"][tip]
        assert not repo.unresolved_maps.exists()
        host.started.clear()
        assert host.land.sweep() == 0 and not host.started
        host.run()
        assert not host.runs()
        assert not host.on_main(topic)
        assert git(host.origin, "rev-parse", "main") == rewind


@pytest.mark.parametrize(("reconciliation_offline", "singleton"), [(False, False), (True, False), (True, True)])
def test_rewound_main_holds_even_a_conflicting_topic_after_restart(host, monkeypatch, reconciliation_offline, singleton):
    rewind = git(host.origin, "rev-parse", "main")
    base = host.commit(host.main, "new-base.txt", "this change is removed by a rewind\n")
    git(host.main, "push", "-q", "origin", "main")
    leading = host.branch("first", 1)
    conflict = host.branch("conflict", 1)
    for topic in (leading, conflict):
        host.close(topic)
    ordinary = host.land.Repo(host.main)
    actual_fetch = host.land.Landing.fetch
    refused = False
    attempts = 0

    def tests(_landing, _checkout, tested_base):
        nonlocal refused, attempts
        assert tested_base == base
        attempts += 1
        if singleton and attempts == 1:
            return "fixture combined tests failed"
        git(host.origin, "update-ref", "refs/heads/main", rewind, base)
        refused = True
        return ""

    def fetch(landing, **kwargs):
        if refused and reconciliation_offline:
            raise host.land.Stop("fixture fetch failure after lease was refused")
        return actual_fetch(landing, **kwargs)

    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "tests", tests)
        transient.setattr(host.land.Landing, "fetch", fetch)
        result = host.run()
    assert not result["landed"] and git(host.origin, "rev-parse", "main") == rewind
    assert attempts == (2 if singleton else 1)
    if reconciliation_offline:
        assert ordinary.in_flight.exists()
        assert "fixture fetch failure after lease was refused" in " ".join(result["notes"])
        host.started.clear()
        assert host.land.sweep() == 0 and host.started == [("--if-idle",)]
    result = host.run()
    assert not ordinary.in_flight.exists() and not host.runs()
    assert git(host.origin, "rev-parse", "main") == rewind
    for topic in (leading, conflict):
        assert "rewound or diverged" in result["failed"][git(topic, "rev-parse", "HEAD")]
        assert not host.on_main(topic)


@pytest.mark.parametrize("phase", ["after-push", "after-fetch"])
def test_rewind_after_an_accepted_singleton_stops_dependent_topics(host, monkeypatch, phase):
    base = git(host.origin, "rev-parse", "main")
    leading = host.branch("first", file="first.txt")
    first = git(leading, "rev-parse", "HEAD")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), first)
    second = host.commit(dependent, "dependent.txt", "depends on the first commit\n")
    host.receipt(dependent, second)
    host.close(leading)
    host.close(dependent)
    normal_git = host.land.git
    normal_fetch = host.land.Landing.fetch
    pushed = False
    rewound = False

    def land_git(repo, *args, **kwargs):
        nonlocal pushed, rewound
        result = normal_git(repo, *args, **kwargs)
        if args[0] == "push":
            assert not pushed and args[2] == f"{first}:refs/heads/main" and result.returncode == 0
            pushed = True
            if phase == "after-push":
                git(host.origin, "update-ref", "refs/heads/main", base, first)
                rewound = True
        return result

    def fetch(landing, **kwargs):
        nonlocal rewound
        actual = normal_fetch(landing, **kwargs)
        if phase == "after-fetch" and pushed and not rewound:
            assert actual == first
            git(host.origin, "update-ref", "refs/heads/main", base, first)
            rewound = True
        return actual

    def tests(_landing, checkout, _base):
        return "fixture combined tests fail" if (checkout / "dependent.txt").exists() else ""

    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "tests", tests)
        transient.setattr(host.land, "git", land_git)
        transient.setattr(host.land.Landing, "fetch", fetch)
        result = host.run()
    assert pushed and rewound and not host.on_main(dependent)
    assert "rewound or diverged" in result["failed"][second]
    assert git(host.origin, "rev-parse", "main") == base
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    host.run()
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("phase", ["before-acceptance-record", "after-singleton"])
def test_restart_after_accepted_singleton_holds_dependents_if_main_rewinds(host, phase):
    base = git(host.origin, "rev-parse", "main")
    leading = host.branch("first", file="first.txt")
    first = git(leading, "rev-parse", "HEAD")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), first)
    second = host.commit(dependent, "dependent.txt", "depends on the first commit\n")
    host.receipt(dependent, second)
    host.close(leading)
    host.close(dependent)
    driver = ("import importlib.util,os,signal,sys\n"
              "spec=importlib.util.spec_from_file_location('land',sys.argv[1])\n"
              "land=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(land)\n"
              "phase=sys.argv[3]\n"
              "real_git=land.git\nreal_attempt=land.Landing.attempt\n"
              "def interrupted_git(path,*args,**options):\n"
              "    result=real_git(path,*args,**options)\n"
              "    if phase=='before-acceptance-record' and args[0]=='push' and not result.returncode:\n"
              "        os.kill(os.getpid(),signal.SIGKILL)\n"
              "    return result\n"
              "def interrupted_attempt(self,records,**kwargs):\n"
              "    result=real_attempt(self,records,**kwargs)\n"
              "    if phase=='after-singleton' and result and len(records)==1:\n"
              "        os.kill(os.getpid(),signal.SIGKILL)\n"
              "    return result\n"
              "land.git=interrupted_git\nland.Landing.attempt=interrupted_attempt\n"
              "land.Landing.tests=lambda self, tree, base: 'fixture combined test failure' if (tree/'dependent.txt').exists() else ''\n"
              "sys.exit(land.run(land.Repo(sys.argv[2]),False))\n")
    worker = subprocess.run([sys.executable, "-c", driver, str(host.scripts / "fleet-land.py"), str(host.main), phase],
                            capture_output=True, timeout=30)
    assert worker.returncode == -signal.SIGKILL, worker.stderr
    assert git(host.origin, "rev-parse", "main") == first
    repo = host.land.Repo(host.main)
    if phase == "before-acceptance-record":
        assert "accepted" not in host.land.read_json(repo.in_flight)
    else:
        assert not repo.in_flight.exists()
        assert host.land.read_json(repo.last)["main_floor"]["tip"] == first
    git(host.origin, "update-ref", "refs/heads/main", base, first)
    result = host.run()
    assert second in result["failed"] and not host.on_main(dependent)
    assert not repo.in_flight.exists() and not host.runs()
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("interrupted", [False, True])
def test_unknown_push_response_and_rewind_hold_already_accepted_commit(host, monkeypatch, interrupted):
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("accepted", file="accepted.txt")
    tip = git(topic, "rev-parse", "HEAD")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), tip)
    second = host.commit(dependent, "dependent.txt", "depends on the accepted push\n")
    host.receipt(dependent, second)
    host.close(topic)
    real = host.land.git

    def git_without_reply(repo, *args, **kwargs):
        result = real(repo, *args, **kwargs)
        if args[0] != "push":
            return result
        assert result.returncode == 0 and git(host.origin, "rev-parse", "main") == tip
        host.close(dependent)
        git(host.origin, "update-ref", "refs/heads/main", base, tip)
        if interrupted:
            raise KeyboardInterrupt()
        return subprocess.CompletedProcess(args, 128, "", "fixture lost the push response")

    with monkeypatch.context() as transient:
        transient.setattr(host.land, "git", git_without_reply)
        if interrupted:
            with pytest.raises(KeyboardInterrupt):
                host.run()
        else:
            result = host.run()
    if interrupted:
        result = host.run()
    assert "unconfirmed" in result["failed"][second] or "did not confirm" in result["failed"][second]
    assert "accepted" in result["left_out"]
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    host.run()
    assert git(host.origin, "rev-parse", "main") == base and not host.on_main(topic)


def test_newer_cohort_ancestry_survives_a_rewind_to_the_previous_push(host, monkeypatch):
    leading = host.branch("first", file="first.txt")
    first = git(leading, "rev-parse", "HEAD")
    host.close(leading)
    external = host.tmp / "wt-external"
    git(host.main, "worktree", "add", "-q", "-b", "external", str(external), first)
    advance = host.commit(external, "external.txt", "new external advance\n")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), advance)
    second = host.commit(dependent, "dependent.txt", "depends on the external advance\n")
    host.receipt(dependent, second)
    actual_git = host.land.git
    actual_fetch = host.land.Landing.fetch
    accepted = False
    observed = 0

    def land_git(path, *args, **kwargs):
        nonlocal accepted
        result = actual_git(path, *args, **kwargs)
        if args[0] == "push":
            assert not accepted and args[2] == f"{first}:refs/heads/main" and result.returncode == 0
            accepted = True
            git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
            host.close(dependent)
        return result

    def fetch(landing, **kwargs):
        nonlocal observed
        actual = actual_fetch(landing, **kwargs)
        if actual == advance and accepted:
            observed += 1
            if observed == 2:
                git(host.origin, "update-ref", "refs/heads/main", first, advance)
        return actual

    with monkeypatch.context() as transient:
        transient.setattr(host.land, "git", land_git)
        transient.setattr(host.land.Landing, "fetch", fetch)
        result = host.run()
    assert observed == 2 and result["landed"] == ["first"]
    assert "rewound or diverged" in result["failed"][second]
    assert git(host.origin, "rev-parse", "main") == first
    assert not host.on_main(dependent)


def test_stale_lease_successor_becomes_a_floor_for_the_retry(host, monkeypatch):
    base = git(host.origin, "rev-parse", "main")
    external = host.branch("external", file="advance.txt", reviewed=False)
    advance = git(external, "rev-parse", "HEAD")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), advance)
    tip = host.commit(dependent, "dependent.txt", "depends on the transient advance\n")
    host.receipt(dependent, tip)
    host.close(dependent)
    actual_fetch = host.land.Landing.fetch
    tested = []

    def tests(_landing, _checkout, source_base):
        tested.append(source_base)
        git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
        return ""

    def fetch(landing, **kwargs):
        actual = actual_fetch(landing, **kwargs)
        if actual == advance:
            git(host.origin, "update-ref", "refs/heads/main", base, advance)
        return actual

    with monkeypatch.context() as transient:
        transient.setattr(host.land.Landing, "tests", tests)
        transient.setattr(host.land.Landing, "fetch", fetch)
        result = host.run()
    assert tested == [base] and "rewound or diverged" in result["failed"][tip]
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    assert git(host.origin, "rev-parse", "main") == base and not host.on_main(dependent)


def test_rewind_holds_topics_from_all_previous_accepted_groups(host):
    base = git(host.origin, "rev-parse", "main")
    repo = host.land.Repo(host.main)
    first = host.branch("first", file="first.txt")
    host.close(first)
    first_record = host.land.read_json(repo.record_path("first"))
    assert host.run()["landed"] == ["first"]
    second = host.branch("second", file="second.txt")
    host.close(second)
    second_record = host.land.read_json(repo.record_path("second"))
    assert host.run()["landed"] == ["second"]
    tip = git(second, "rev-parse", "HEAD")
    git(host.origin, "update-ref", "refs/heads/main", base, tip)
    git(host.main, "fetch", "-q", "origin", "main")
    # Represent a concurrent session that restored an already-observed ready record.
    for record in (first_record, second_record):
        host.land.write_json(repo.record_path(record["branch"]), record)
    result = host.run()
    assert all("rewound or diverged" in result["failed"][git(topic, "rev-parse", "HEAD")]
               for topic in (first, second))
    host.started.clear()
    assert host.land.sweep() == 0 and not host.started
    host.run()
    assert git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("interrupt_at", ["combined-tests", "push-reconciliation"])
def test_observed_base_is_durable_before_landing_more_topics(host, monkeypatch, interrupt_at):
    base = git(host.origin, "rev-parse", "main")
    external = host.branch("external", file="external.txt", reviewed=False)
    advance = git(external, "rev-parse", "HEAD")
    queued = []
    for name in ("one", "two"):
        tree = host.tmp / f"wt-{name}"
        git(host.main, "worktree", "add", "-q", "-b", name, str(tree), advance)
        tip = host.commit(tree, f"{name}.txt", "depends on the external advance\n")
        host.receipt(tree, tip)
        host.close(tree)
        queued.append(tip)
    repo = host.land.Repo(host.main)
    if interrupt_at == "push-reconciliation":
        host.land.write_json(repo.in_flight, {"repo": str(host.main), "base": base,
            "tip": queued[0], "branches": ["one"], "candidates": [{"branch": "one", "tip": queued[0]}]})
        git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
        real_reconcile = host.land.Landing.reconcile_push

        def interrupted_reconcile(landing, remote):
            assert remote == advance
            real_reconcile(landing, remote)
            git(host.origin, "update-ref", "refs/heads/main", base, advance)
            raise SystemExit("fixture restart after reconciliation")

        with monkeypatch.context() as transient:
            transient.setattr(host.land.Landing, "reconcile_push", interrupted_reconcile)
            with pytest.raises(SystemExit, match="fixture restart"):
                host.run()
    else:
        real_fetch = host.land.Landing.fetch
        fetches = 0

        def advancing_fetch(landing, **kwargs):
            nonlocal fetches
            tip = real_fetch(landing, **kwargs)
            fetches += 1
            if fetches == 1:
                git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
            return tip

        def interrupted_tests(_landing, _checkout, tested_base):
            assert tested_base == advance
            git(host.origin, "update-ref", "refs/heads/main", base, advance)
            raise SystemExit("fixture restart after failed combined tests")

        with monkeypatch.context() as transient:
            transient.setattr(host.land.Landing, "fetch", advancing_fetch)
            transient.setattr(host.land.Landing, "tests", interrupted_tests)
            with pytest.raises(SystemExit, match="fixture restart"):
                host.run()
    assert host.land.read_json(repo.last)["main_floor"]["tip"] == advance
    result = host.run()
    assert all(tip in result["failed"] for tip in queued)
    assert not host.runs() and git(host.origin, "rev-parse", "main") == base


@pytest.mark.parametrize("outcome", ["lost-accepted-response", "accepted-journal", "unconfirmed-rejection"])
def test_ordinary_reconciliation_keeps_the_first_forward_observation(host, monkeypatch, outcome):
    base = git(host.origin, "rev-parse", "main")
    leading = host.branch("first", file="first.txt")
    first = git(leading, "rev-parse", "HEAD")
    host.close(leading)
    external = host.tmp / "wt-external"
    accepted_tip = base if outcome == "unconfirmed-rejection" else first
    git(host.main, "worktree", "add", "-q", "-b", "external", str(external), accepted_tip)
    advance = host.commit(external, "advance.txt", "external forward change\n")
    dependent = host.tmp / "wt-dependent"
    git(host.main, "worktree", "add", "-q", "-b", "dependent", str(dependent), advance)
    second = host.commit(dependent, "dependent.txt", "depends on the external change\n")
    host.receipt(dependent, second)
    repo = host.land.Repo(host.main)

    if outcome == "accepted-journal":
        git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
        host.close(dependent)
        host.land.write_json(repo.last, {"main": first, "ordinary_floor": {"tip": advance}})
        host.land.write_json(repo.in_flight, {"base": base, "tip": first, "branches": ["first"],
            "candidates": [{"branch": "first", "tip": first}], "accepted": True})
        git(host.origin, "update-ref", "refs/heads/main", first, advance)
        result = host.run()
    else:
        normal_git = host.land.git
        normal_fetch = host.land.Landing.fetch
        observed = False

        def ambiguous_push(path, *args, **kwargs):
            if args[0] != "push":
                return normal_git(path, *args, **kwargs)
            if outcome == "lost-accepted-response":
                assert normal_git(path, *args, **kwargs).returncode == 0
            git(external, "push", "-q", "origin", "HEAD:refs/heads/main")
            host.close(dependent)
            return subprocess.CompletedProcess(args, 128, "", "no confirmed response")

        def fetch_before_rewind(landing, **kwargs):
            nonlocal observed
            actual = normal_fetch(landing, **kwargs)
            if actual == advance and not observed:
                observed = True
                git(host.origin, "update-ref", "refs/heads/main", accepted_tip, advance)
            return actual

        with monkeypatch.context() as transient:
            transient.setattr(host.land, "git", ambiguous_push)
            transient.setattr(host.land.Landing, "fetch", fetch_before_rewind)
            host.run()
        assert observed
        result = host.run()

    assert "rewound or diverged" in result["failed"][second]
    assert not host.on_main(dependent)
    assert git(host.origin, "rev-parse", "main") == accepted_tip



def test_ordinary_ancestry_error_preserves_floor_and_push_journal(host, monkeypatch):
    base = git(host.origin, "rev-parse", "main")
    topic = host.branch("first", file="first.txt")
    tip = git(topic, "rev-parse", "HEAD")
    host.close(topic)
    repo = host.land.Repo(host.main)
    floor = {"tip": tip}
    journal = {"base": base, "tip": tip, "branches": ["first"],
               "candidates": [{"branch": "first", "tip": tip}], "accepted": True}
    host.land.write_json(repo.last, {"ordinary_floor": floor})
    host.land.write_json(repo.in_flight, journal)
    normal_git = host.land.git

    def ancestry_error(path, *args, **kwargs):
        if args == ("merge-base", "--is-ancestor", tip, base):
            return subprocess.CompletedProcess(args, 128, "", "fixture ancestry unavailable")
        return normal_git(path, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", ancestry_error)
    result = host.run()
    assert "fixture ancestry unavailable" in " ".join(result["notes"])
    assert host.land.read_json(repo.last)["main_floor"] == floor
    assert host.land.read_json(repo.in_flight) == journal
    assert git(host.origin, "rev-parse", "main") == base


def test_no_answer_from_the_tests_pushes_nothing_and_keeps_the_record(host):
    one = host.branch("one", 1)
    host.runner("exit 2")
    host.close(one)
    assert "no answer (exit 2)" in host.run()["notes"][0] and not host.on_main(one)
    host.runner("exit 0")
    assert host.run()["landed"] == ["one"]


def test_main_moving_during_the_tests_starts_again(host):
    one = host.branch("one", 1)
    other = host.branch("other", file="other.py", reviewed=False)       # its owner pushes it by hand
    host.runner(f'git -C "{other}" push -q origin HEAD:main')
    host.close(one)
    assert host.run()["landed"] == ["one"] and len(host.runs()) == 2
    assert "other.py" in git(host.origin, "ls-tree", "--name-only", "main").split()


def test_a_refused_push_is_reported_with_the_hooks_text(host):
    one = host.branch("one", 1)
    hook = host.hooks / "pre-push"
    hook.write_text("#!/bin/sh\necho 'BLOCKED: the reason' >&2\nexit 1\n")
    hook.chmod(0o755)
    host.close(one)
    assert "BLOCKED: the reason" in host.run()["notes"][0] and not host.on_main(one)
    assert "BLOCKED: the reason" in host.land.status(host.land.Repo(one))


@pytest.mark.parametrize("why", ["changes", "branch", "lock"])
def test_a_main_checkout_in_use_is_left_alone(host, why):
    one = host.branch("one", 1)
    head = git(host.main, "rev-parse", "HEAD")
    if why == "changes":
        (host.main / "wip.py").write_text("mine\n")
    elif why == "branch":
        git(host.main, "checkout", "-q", "-b", "work")
    host.close(one)
    if why == "lock":
        host.lock(host.main)
    result = host.run()
    assert result["landed"] == ["one"] and "was not updated" in result["notes"][0]
    assert git(host.main, "rev-parse", "HEAD") == head


def test_a_range_that_needs_a_full_run_gets_one(host):
    (host.main / ".github/workflows").mkdir(parents=True)
    host.commit(host.main, ".github/workflows/ci-self-hosted.yml", "on: push\n")
    git(host.main, "push", "-q", "origin", "main")
    one = host.branch("one", file="conftest.py")
    host.close(one)
    assert host.run()["landed"] == ["one"]
    assert host.runs() == ["ci-offload.sh --full --alone"]


def test_the_hourly_check_lands_what_nobody_landed(host):
    one, two = host.branch("one", 1), host.branch("two", 10)
    host.lock(two, minutes_ago=5)
    host.close(one)
    host.land.sweep()
    assert host.started == []                                       # a session is still working
    path = host.land.Repo(one).record_path("one")
    path.write_text(json.dumps({**json.loads(path.read_text()), "at": time.time() - host.land.MAX_WAIT_S - 1}))
    host.land.sweep()
    assert host.started == [("--if-idle",)]                         # but not for ever
    host.close(one)
    host.lock(two, minutes_ago=90)
    host.started.clear()
    host.land.sweep()
    assert host.started == [("--if-idle",)]                         # that session is dead


def test_two_landers_at_once_push_once(host):
    host.close(host.branch("one", 1))
    host.runner("sleep 1")
    cmd = [sys.executable, str(host.scripts / "fleet-land.py"), "run", "--repo", str(host.main)]
    both = [subprocess.Popen(cmd, env=os.environ.copy(), stdout=subprocess.DEVNULL) for _ in range(2)]
    assert [p.wait(60) for p in both] == [0, 0]
    assert len(host.runs()) == 1


def test_known_bad_changes_that_pass_alone_and_fail_together(host):
    one, two = host.branch("one", 1), host.branch("two", 10)
    host.close(one), host.close(two)
    host.runner("! { grep -q one shared.py && grep -q two shared.py; }")
    result = host.run()
    assert result["landed"] == ["one"] and "tests fail" in result["left_out"]["two"]
    assert host.on_main(one) and not host.on_main(two)


@pytest.mark.parametrize("how", ["amended", "deleted"])
def test_known_bad_a_commit_that_left_its_branch_is_named_not_dropped(host, how):
    one = host.branch("one", 1)
    tip = git(one, "rev-parse", "HEAD")
    host.close(one)
    if how == "amended":
        git(one, "commit", "-q", "--amend", "-m", "again")
    else:
        git(one, "checkout", "-q", "--detach")
        git(one, "branch", "-q", "-D", "one")
    repo = host.land.Repo(host.main)
    assert "cannot land" in host.land.status(repo) and tip[:9] in host.land.status(repo)
    result = host.run()
    assert result["landed"] == [] and "close it again" in result["left_out"]["one"]
    assert not host.on_main(one) and "close it again" in host.land.status(repo)
    assert repo.gone() == []                                        # named once, then the owner closes again


def test_status_with_nothing_recorded(host):
    assert host.land.status(host.land.Repo(host.main)) == "nothing is recorded"


def test_known_bad_a_push_that_never_ends_is_stopped_and_named(host, monkeypatch):
    """The hook's child keeps the pipes open, so stopping git alone would still wait for it."""
    tree = host.branch("one", 2)
    host.close(tree)
    hook = host.hooks / "pre-push"
    hook.write_text("#!/bin/sh\nsleep 60 &\nwait\n")
    hook.chmod(0o755)
    monkeypatch.setitem(host.land.GIT_LIMIT_S, "push", 1)
    began = time.time()
    host.land.run(host.land.Repo(tree), False)
    assert time.time() - began < 30
    assert "stopped after 1 s" in host.land.status(host.land.Repo(tree))
    hook.unlink()
    monkeypatch.setitem(host.land.GIT_LIMIT_S, "push", 60)
    host.land.run(host.land.Repo(tree), False)
    assert not host.on_main(tree)                       # an unconfirmed push is held until a new close
    host.close(tree)
    host.land.run(host.land.Repo(tree), False)
    assert "one on main" in host.land.status(host.land.Repo(tree))


def test_a_push_that_arrived_before_it_was_stopped_counts_as_landed(host, monkeypatch):
    tree = host.branch("one", 2)
    host.close(tree)
    real = host.land.git

    def stopped(repo, *args, **kwargs):
        r = real(repo, *args, **kwargs)
        return subprocess.CompletedProcess(r.args, 124, "", "stopped") if args[0] == "push" else r

    monkeypatch.setattr(host.land, "git", stopped)
    host.land.run(host.land.Repo(tree), False)
    assert "one on main" in host.land.status(host.land.Repo(tree))


def test_an_indeterminate_push_ancestry_keeps_the_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    tree = host.branch("one", 2)
    host.close(tree)
    repo = host.land.Repo(host.main)
    real = host.land.git
    push_attempted = False

    def uncertain(path, *args, **kwargs):
        nonlocal push_attempted
        if args[0] == "push":
            push_attempted = True
            return subprocess.CompletedProcess(args, 1, "", "unknown push result")
        if push_attempted and args[:2] == ("merge-base", "--is-ancestor"):
            return subprocess.CompletedProcess(args, 128, "", "Git is unavailable")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(host.land, "git", uncertain)
    result = host.run()
    assert push_attempted and repo.in_flight.is_file()
    assert not result["landed"] and not repo.unresolved_maps.exists()
    assert "could not reconcile" in " ".join(result["notes"])


def test_an_incomplete_push_journal_blocks_the_next_ready_branch(host):
    tree = host.branch("next", 1)
    host.close(tree)
    repo = host.land.Repo(host.main)
    journal = {"base": git(host.main, "rev-parse", "HEAD")}
    host.land.write_json(repo.in_flight, journal)
    result = host.run()
    assert json.loads(repo.in_flight.read_text()) == journal
    assert not host.on_main(tree) and not result["landed"]
    assert "incomplete push journal" in " ".join(result["notes"])


def test_an_unreadable_recovery_updater_holds_ready_branches(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = Host(tmp_path, monkeypatch, name="steadfaste-fleet")
    ready = host.branch("ready", 1)
    host.close(ready)
    rejected = host.branch("rejected", 2)
    repo = host.land.Repo(host.main)
    journal = {"base": git(host.main, "rev-parse", "HEAD"), "rejected_tip": git(rejected, "rev-parse", "HEAD")}
    host.land.write_json(repo.unresolved_maps, journal)
    result = host.run()
    assert json.loads(repo.unresolved_maps.read_text()) == journal
    assert not host.on_main(ready)
    assert "cannot classify the recovery updater" in " ".join(result["notes"])
