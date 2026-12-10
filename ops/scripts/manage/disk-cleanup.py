#!/usr/bin/env python3
"""Hourly disk cleanup: old disposable temp trees, and docker's safe prunes.

Temp: only trees the fleet knows are throwaway — pytest run directories, the
fleet test suite's own temp directories, and Claude Code session scratch — and
only once nothing inside them has changed for the stated age.
Docker: dangling images and week-old build cache. Never containers, volumes or
tagged images.

  disk-cleanup.py           # report only
  disk-cleanup.py --apply
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DAY = 86400
TEST_AGE = DAY              # pytest and fleet test directories
SESSION_AGE = 7 * DAY       # an agent session's scratch space
TEST_PREFIXES = ("non-hermes-repo-id", "blob-conc", "orchident", "vpf-classify",
                 "per-blob-record", "rereview", "ensure-pytest", "blob-cov", "nested-repo",
                 "precommit-scope-selftest")
DOCKER_PRUNES = [
    ["docker", "image", "prune", "-f"],
    ["docker", "builder", "prune", "-f", "--filter", "until=168h"],
]


def _mine(path: Path) -> bool:
    """A real directory this user owns (never a link out of the temp area)."""
    try:
        return path.is_dir() and not path.is_symlink() and path.stat().st_uid == os.getuid()
    except OSError:
        return False


def _idle(path: Path, age: float) -> bool:
    """True only when everything inside is older than age. Unreadable means busy."""
    limit = time.time() - age
    stack = [str(path)]
    try:
        if path.lstat().st_mtime > limit:
            return False
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.stat(follow_symlinks=False).st_mtime > limit:
                        return False
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
    except OSError:
        return False
    return True


def _children(path: Path) -> list[Path]:
    try:
        return sorted(p for p in path.iterdir() if _mine(p))
    except OSError:
        return []


def candidates(tmp_roots: list[Path], claude_root: Path) -> list[tuple[Path, float]]:
    found: list[tuple[Path, float]] = []
    for root in tmp_roots:
        for child in _children(root):
            if child.name.startswith("pytest-of-"):
                found += [(run, TEST_AGE) for run in _children(child)]
            elif child.name.startswith(TEST_PREFIXES):
                found.append((child, TEST_AGE))
    for project in _children(claude_root):
        found += [(session, SESSION_AGE) for session in _children(project)]
    return found


def clean_temp(tmp_roots: list[Path], claude_root: Path, apply: bool) -> list[str]:
    done = []
    for path, age in candidates(tmp_roots, claude_root):
        if not _idle(path, age):
            continue
        if apply:
            shutil.rmtree(path, ignore_errors=True)
        done.append(str(path))
    return done


def clean_docker(apply: bool) -> list[str]:
    if not apply or not shutil.which("docker"):
        return []
    done = []
    for cmd in DOCKER_PRUNES:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            done.append(f"{' '.join(cmd)}: {type(exc).__name__}")
            continue
        lines = (r.stdout or r.stderr).strip().splitlines()
        last = lines[-1] if lines else ""
        if r.returncode != 0 or (last and not last.rstrip().endswith("0B")):
            done.append(f"{' '.join(cmd)}: {last}")
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    roots = list(dict.fromkeys([Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()]))
    claude = Path("/tmp").resolve() / f"claude-{os.getuid()}"
    verb = "removed" if a.apply else "would remove"
    for path in clean_temp(roots, claude, a.apply):
        print(f"disk-cleanup: {verb} {path}")
    for line in clean_docker(a.apply):
        print(f"disk-cleanup: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
