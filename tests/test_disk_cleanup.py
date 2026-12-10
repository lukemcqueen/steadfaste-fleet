"""disk-cleanup removes only old, known-disposable temp trees and runs only safe docker prunes."""
from __future__ import annotations

import importlib.util
import os
import re
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "scripts" / "manage" / "disk-cleanup.py"


def _load():
    spec = importlib.util.spec_from_file_location("disk_cleanup_t", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tree(path: Path, age_days: float) -> Path:
    path.mkdir(parents=True)
    (path / "f").write_text("x")
    when = time.time() - age_days * 86400
    for p in (path / "f", path):
        os.utime(p, (when, when))
    return path


def _age(path: Path, days: float) -> None:
    when = time.time() - days * 86400
    os.utime(path, (when, when))


def test_old_disposable_trees_go_and_everything_else_stays(tmp_path):
    tmp, claude = tmp_path / "tmpdir", tmp_path / "claude"
    gone = [_tree(tmp / "pytest-of-x" / "pytest-1", 3), _tree(tmp / "blob-conc-abc123", 3),
            _tree(claude / "-home-proj" / "old-session", 10), _tree(claude / "s" / "123", 10)]
    kept = [_tree(tmp / "pytest-of-x" / "pytest-2", 0.1), _tree(tmp / "some-app-cache", 30),
            _tree(claude / "-home-proj" / "recent-session", 2)]
    busy = _tree(claude / "-home-proj" / "old-but-writing", 10)
    (busy / "fresh").write_text("x")
    _age(busy, 10)
    _load().clean_temp([tmp], claude, apply=True)
    assert [p for p in gone if p.exists()] == []
    assert [p for p in kept + [busy] if not p.exists()] == []


def test_report_mode_and_symlinks_remove_nothing(tmp_path):
    outside = _tree(tmp_path / "precious", 30)
    old = _tree(tmp_path / "tmpdir" / "blob-conc-1", 3)
    (tmp_path / "tmpdir" / "blob-conc-link").symlink_to(outside)
    mod = _load()
    assert mod.clean_temp([tmp_path / "tmpdir"], tmp_path / "none", apply=False) == [str(old)]
    assert old.exists()
    mod.clean_temp([tmp_path / "tmpdir"], tmp_path / "none", apply=True)
    assert (outside / "f").exists()


def test_docker_commands_never_touch_containers_volumes_or_tagged_images():
    for cmd in _load().DOCKER_PRUNES:
        assert cmd[:2] in (["docker", "image"], ["docker", "builder"])
        assert not {"-a", "--all", "--volumes"} & set(cmd)


def test_no_fleet_script_runs_a_system_or_volume_prune():
    bad = re.compile(r"docker[\"', ]+(system|volume|container)[\"', ]+prune\b[\"', ]+-")
    offenders = [str(p.relative_to(REPO)) for p in (REPO / "ops" / "scripts").rglob("*")
                 if p.suffix in (".sh", ".py") and bad.search(p.read_text(errors="ignore"))]
    assert offenders == []


def test_the_hourly_job_runs_it():
    text = (REPO / "ops" / "scripts" / "agent" / "agent-worktree-cleanup.sh").read_text()
    assert "disk-cleanup.py" in text and "--apply" in text
