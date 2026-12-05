"""Tests for ops/scripts/security/docker_callers.py (inventory + ratchet)."""
import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "docker_callers", REPO_ROOT / "ops" / "scripts" / "security" / "docker_callers.py")
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)


@pytest.mark.parametrize("line", [
    'subprocess.run(["docker", "exec", "-i", "c", "psql"])',
    "docker exec -i mycortex-postgres psql -U x",
    'cmd = ["sg", "docker", "-c", "x"]',
    'sg docker -c "docker ps"',
    "['docker','exec','c']",
])
def test_exec_patterns_match(line):
    assert dc.EXEC_RE.search(line)


@pytest.mark.parametrize("line", [
    "docker restart langfuse-web-1", 'run(["docker", "compose", "up"])',
    "docker-compose up -d", "docker ps --format x",
])
def test_lifecycle_patterns_match(line):
    assert dc.LIFECYCLE_RE.search(line)


@pytest.mark.parametrize("line", ["the docker group", "dockerfile", "Docker Desktop",
                                  "docker_bin = _docker_bin()", "execute docker"])
def test_non_calls_do_not_match(line):
    assert not dc.EXEC_RE.search(line) and not dc.LIFECYCLE_RE.search(line)


@pytest.mark.parametrize("path,cat", [
    ("plugins/mycortex-mem/__init__.py", "agent-runtime"),
    ("ops/services/mycortex-mem/store.py", "agent-runtime"),
    ("ops/scripts/manage/mycortex", "agent-cli"),
    ("ops/services/tasks/migrate.py", "install-migrate-oneoff"),
    ("ops/scripts/health/heartbeat.py", "orchestrator-container-control"),
    ("random/elsewhere.py", "unclassified"),
])
def test_categories(path, cat):
    assert dc.category(path) == cat


def test_scope_excludes_docs_tests_md_and_self():
    for p in ["docs/x.py", "tests/test_x.py", "README.md", *dc.SELF]:
        assert not dc.in_scope(p)
    assert dc.in_scope("ops/scripts/x.py")


def _repo(tmp_path, files):
    r = tmp_path / "r"
    r.mkdir()
    for name, text in files.items():
        (r / name).parent.mkdir(parents=True, exist_ok=True)
        (r / name).write_text(text)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    g("init", "-q")
    g("add", "-A")
    return r


def test_planted_new_caller_fails_the_ratchet(tmp_path):
    r = _repo(tmp_path, {"ops/a.py": 'run(["docker", "exec", "c"])\n',
                         "plugins/new.py": "os.system('docker exec -i c psql')\n",
                         "docs/ok.py": "docker exec ignored\n"})
    found = dc.scan(r)
    assert set(found) == {"ops/a.py", "plugins/new.py"}
    new, stale = dc.check(found, {"ops/a.py"})
    assert new == ["plugins/new.py"] and stale == []


def test_removed_caller_makes_allowlist_entry_stale(tmp_path):
    r = _repo(tmp_path, {"ops/a.py": "print('no docker here')\n"})
    new, stale = dc.check(dc.scan(r), {"ops/a.py", "ops/gone.py"})
    assert new == [] and stale == ["ops/a.py", "ops/gone.py"]


def test_committed_allowlist_matches_the_tree():
    """The real ratchet: the committed allowlist equals today's callers."""
    new, stale = dc.check(dc.scan(), dc.read_allowlist())
    assert new == [] and stale == [], (new, stale)


def test_cron_mycortex_cli_count_is_reproducible():
    jobs = dc.cron_mycortex_jobs()
    assert isinstance(jobs, list) and all(isinstance(j, str) for j in jobs)
