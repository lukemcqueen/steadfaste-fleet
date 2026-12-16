"""Tests for ops/scripts/security/docker_callers.py (inventory + ratchet)."""
import importlib.util
import os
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


def _manifest(tmp_path, text):
    (tmp_path / "ops" / "install").mkdir(parents=True)
    (tmp_path / dc.CRON_MANIFEST).write_text(text)
    (tmp_path / "ops" / "scripts" / "manage").mkdir(parents=True)
    (tmp_path / dc.MYCORTEX_CLI).write_text(
        'sub.add_parser("search")\nsub.add_parser("list")\nsub.add_parser("stats")\n')
    return tmp_path


@pytest.mark.parametrize("shape", ["crons", "decoy-first"])
def test_cron_mycortex_matching_on_fixture(tmp_path, shape):
    """Only the `crons` key counts, even when an unrelated list comes first."""
    jobs = """
- name: uses-cli
  prompt: 'run `mycortex search "x" --limit 3` then mycortex stats'
- name: names-container-only
  prompt: 'check mycortex-postgres health and ~/mycortex/notes'
- name: path-not-cli
  prompt: 'run ~/.local/bin/mycortex-sync now'
- name: word-only
  prompt: 'the mycortex brain'
- name: uses-cli-2
  prompt: "mycortex list -n 30"
- name: no-prompt
  command: mycortex search x
"""
    jobs = jobs.replace("- name: no-prompt\n  command: mycortex search x\n",
                        "- name: no-prompt\n  schedule: daily\n")
    body = "\n".join("  " + ln for ln in jobs.splitlines())
    if shape == "decoy-first":
        text = "version: 1\ndecoy:\n  - name: decoy\n    prompt: mycortex search x\ncrons:\n" + body
    else:
        text = "version: 1\ncrons:\n" + body
    r = _manifest(tmp_path, text)
    assert dc.cron_mycortex_jobs(r) == ["uses-cli", "uses-cli-2"]


@pytest.mark.parametrize("text", [
    "- name: [unclosed", "just a string", "42", "{a: 1}", "",
    "- name: top-level-list\n  prompt: mycortex search x",
    "other: [{name: a, prompt: mycortex search x}]",
    "crons: {name: a}",
    "crons:\n  - prompt: mycortex search x",
    "crons:\n  - just-a-string",
    "crons:\n  - name: a\n    prompt: 42",
    "crons:\n  - name: a\n    prompt: [mycortex search x]",
    "crons:\n  - name: a\n    prompt: null",
], ids=["malformed", "scalar", "number", "no-list", "empty", "bare-list",
        "wrong-key", "crons-not-list", "job-without-name", "job-not-mapping",
        "prompt-int", "prompt-list", "prompt-null"])
def test_cron_manifest_failures_raise_never_empty(tmp_path, text):
    with pytest.raises(dc.InventoryError):
        dc.cron_mycortex_jobs(_manifest(tmp_path, text))


def test_subcommands_come_from_the_real_cli():
    subs = dc.mycortex_subcommands()
    assert {"search", "list", "stats"} <= set(subs)
    assert "brain" not in subs


def test_cli_without_subcommands_raises(tmp_path):
    (tmp_path / "ops" / "scripts" / "manage").mkdir(parents=True)
    (tmp_path / dc.MYCORTEX_CLI).write_text("print('x')\n")
    with pytest.raises(dc.InventoryError):
        dc.mycortex_subcommands(tmp_path)


def test_missing_cron_manifest_raises(tmp_path):
    with pytest.raises(dc.InventoryError):
        dc.cron_mycortex_jobs(tmp_path)


def test_real_manifest_count_matches_independent_parse():
    """Pin today's real count against an independent parse of the manifest."""
    import re
    import yaml
    data = yaml.safe_load((REPO_ROOT / dc.CRON_MANIFEST).read_text())
    jobs = data["crons"]
    import ast
    tree = ast.parse((REPO_ROOT / dc.MYCORTEX_CLI).read_text())
    subs = sorted({n.args[0].value for n in ast.walk(tree)
                   if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_parser"
                   and isinstance(n.func.value, ast.Name) and n.func.value.id == "sub"
                   and n.args and isinstance(n.args[0], ast.Constant)})
    rx = re.compile(r"(?:^|[\s`'\"(])mycortex\s+(?:" + "|".join(subs) + r")\b")
    expected = [j["name"] for j in jobs if isinstance(j, dict) and rx.search(str(j.get("prompt", "")))]
    assert dc.cron_mycortex_jobs() == expected


def test_unreadable_tracked_file_fails_the_inventory(tmp_path, monkeypatch):
    r = _repo(tmp_path, {"ops/a.py": "docker exec x\n", "ops/b.py": "x\n"})
    real = Path.read_bytes

    def flaky(self, *a, **k):
        if self.name == "b.py":
            raise PermissionError("denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_bytes", flaky)
    with pytest.raises(dc.InventoryError):
        dc.scan(r)


def test_missing_tracked_file_fails_the_inventory(tmp_path):
    r = _repo(tmp_path, {"ops/a.py": "docker exec x\n", "ops/b.py": "x\n"})
    (r / "ops" / "b.py").unlink()                 # tracked, deleted from worktree
    with pytest.raises(dc.InventoryError, match="ops/b.py"):
        dc.scan(r)


def test_submodule_is_skipped_not_failed(tmp_path):
    r = _repo(tmp_path, {"ops/a.py": "docker exec x\n"})
    sha = subprocess.run(["git", "-C", str(r), "hash-object", "-t", "commit", "--stdin"],
                         input=b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\n"
                               b"author a <a@x> 0 +0000\ncommitter a <a@x> 0 +0000\n\nx\n",
                         capture_output=True, check=True).stdout.decode().strip()
    subprocess.run(["git", "-C", str(r), "update-index", "--add", "--cacheinfo",
                    f"160000,{sha},vendor/sub"], check=True, capture_output=True)
    assert set(dc.scan(r)) == {"ops/a.py"}


def _repo_with_link(tmp_path, files, link, target, extra_links=()):
    """A git repo where files AND every symlink exist BEFORE the one `git add`,
    so every link is tracked (mode 120000)."""
    r = tmp_path / "r"
    r.mkdir()
    for name, text in files.items():
        (r / name).parent.mkdir(parents=True, exist_ok=True)
        (r / name).write_text(text)
    for lk, tg in ((link, target), *extra_links):
        (r / lk).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(tg, r / lk)
    subprocess.run(["git", "-C", str(r), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    return r


def test_symlink_to_tracked_caller_is_scanned_via_target(tmp_path):
    r = _repo_with_link(tmp_path, {"ops/real.py": "docker exec x\n"},
                        "ops/link.py", "real.py")
    assert set(dc.scan(r)) == {"ops/real.py"}


@pytest.mark.parametrize("target", ["missing.py", "/etc/hostname", "../../outside.py"],
                         ids=["dangling", "absolute-outside", "relative-outside"])
def test_unresolvable_symlink_fails_closed(tmp_path, target):
    (tmp_path / "outside.py").write_text("docker exec x\n")
    r = _repo_with_link(tmp_path, {"ops/a.py": "x\n"}, "ops/link.py", target)
    with pytest.raises(dc.InventoryError, match="ops/link.py"):
        dc.scan(r)


def test_job_without_prompt_is_a_valid_non_match(tmp_path):
    r = _manifest(tmp_path, "crons:\n  - name: script-only\n    schedule: daily\n"
                            "  - name: uses\n    prompt: mycortex stats\n")
    assert dc.cron_mycortex_jobs(r) == ["uses"]


def test_chained_symlink_to_tracked_caller_is_scanned_via_target(tmp_path):
    r = _repo_with_link(tmp_path, {"ops/real.py": "docker exec x\n"},
                        "ops/link1.py", "real.py",
                        extra_links=[("ops/link2.py", "link1.py")])  # link2 -> link1 -> real
    modes = dict(dc._tracked(r))
    assert modes["ops/link1.py"] == modes["ops/link2.py"] == "120000"   # both TRACKED links
    assert modes["ops/real.py"] == "100644"
    assert set(dc.scan(r)) == {"ops/real.py"}


@pytest.mark.parametrize("target", ["../docs/run.py", "../tests/helper.sh", "../notes.md"])
def test_in_scope_symlink_to_out_of_scope_caller_is_inventoried(tmp_path, target):
    """A link in scope must not launder docker use hidden in an out-of-scope file."""
    name = target[3:]
    r = _repo_with_link(tmp_path, {name: "docker exec x\n", "ops/a.py": "x\n"},
                        "ops/link.py", target)
    assert set(dc.scan(r)) == {"ops/link.py"}


def test_in_scope_symlink_to_clean_out_of_scope_file_is_not_flagged(tmp_path):
    r = _repo_with_link(tmp_path, {"docs/run.py": "print(1)\n", "ops/a.py": "x\n"},
                        "ops/link.py", "../docs/run.py")
    assert dc.scan(r) == {}


def test_chained_symlink_ending_dangling_fails_closed(tmp_path):
    r = _repo_with_link(tmp_path, {"ops/a.py": "x\n"}, "ops/link1.py", "missing.py",
                        extra_links=[("ops/link2.py", "link1.py")])
    modes = dict(dc._tracked(r))
    assert modes["ops/link1.py"] == modes["ops/link2.py"] == "120000"
    with pytest.raises(dc.InventoryError):
        dc.scan(r)


@pytest.mark.parametrize("blob", [
    b"\xff\xfe" + b'run(["docker", "exec", "c"])\n',          # invalid UTF-8 before
    b'run(["docker", "exec", "c"])' + b"\x80\x81\n",          # invalid UTF-8 after
    b"\x00\x01binary\x00docker exec -i c psql\x00",          # NULs around it
    "docker exec \u00e9t\u00e9\n".encode("latin-1"),          # latin-1, not UTF-8
], ids=["bad-prefix", "bad-suffix", "binary", "latin1"])
def test_undecodable_bytes_never_hide_a_caller(tmp_path, blob):
    r = tmp_path / "r"
    (r / "ops").mkdir(parents=True)
    (r / "ops" / "x.bin").write_bytes(blob)
    subprocess.run(["git", "-C", str(r), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    assert "exec" in dc.scan(r)["ops/x.bin"]["kinds"]


def test_non_utf8_tracked_filename_is_scanned(tmp_path):
    """A tracked filename with invalid UTF-8 bytes is decoded with os.fsdecode
    and scanned: a caller hiding behind such a name is still found."""
    r = tmp_path / "r"
    (r / "ops").mkdir(parents=True)
    bad = os.fsencode(str(r / "ops")) + b"/caller-\xff\xfe.sh"
    try:
        with open(bad, "wb") as fh:
            fh.write(b"docker exec -i c psql\n")
    except OSError:
        # APFS (macOS) rejects non-UTF8 names; the scanner path is covered on Linux.
        pytest.skip("filesystem cannot hold a non-UTF8 filename")
    subprocess.run(["git", "-C", str(r), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    found = dc.scan(r)
    assert len(found) == 1
    (path,) = found
    assert os.fsencode(path) == b"ops/caller-\xff\xfe.sh"
    assert found[path]["kinds"] == ["exec"]


def test_non_utf8_path_round_trips_allowlist_and_prints(tmp_path, capsys):
    p = os.fsdecode(b"ops/caller-\xff.sh")
    allow = tmp_path / "allow"
    dc.write_allowlist({p: {}}, allow)
    assert dc.read_allowlist(allow) == {p}
    print(dc._show(p))                           # must not raise UnicodeEncodeError
    assert "\\xff" in capsys.readouterr().out


def test_git_failure_is_inventory_error(tmp_path):
    with pytest.raises(dc.InventoryError):
        dc.scan(tmp_path / "not-a-repo")


def test_main_exits_2_on_incomplete_inventory(monkeypatch):
    def boom(*a, **k):
        raise dc.InventoryError("x")
    monkeypatch.setattr(dc, "scan", boom)
    for argv in ([], ["--json"], ["--check"], ["--write-allowlist"]):
        assert dc.main(argv) == 2
