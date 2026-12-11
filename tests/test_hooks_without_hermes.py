#!/usr/bin/env python3
"""The installed git hooks must not require Hermes on a host that does not have it."""
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PRE_COMMIT = REPO / "ops" / "scripts" / "pre-commit-score"
POST_PUSH = REPO / "ops" / "scripts" / "post-push-audit"
MISSING = "Governance enforcer plugin not found"


def _env(home: Path, **extra: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "TELEGRAM_")) and k not in ("AGENT_NAME", "AGENT_ID")}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", **extra)
    return env


def _repo(tmp: Path, env: dict) -> Path:
    repo = tmp / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    for key, value in (("user.name", "sample-agent"), ("user.email", "sample@fleet.local")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True, env=env)
    (repo / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, env=env)
    return repo


def _pre_commit(tmp: Path, hermes_marker: str) -> str:
    home = tmp / "home"
    (home / ".steadfaste-fleet").mkdir(parents=True)
    (home / ".steadfaste-fleet" / "agent.env").write_text("AGENT_NAME=sample\n")
    # An installed host: the global git config points at the fleet hooks directory.
    hooks = home / ".steadfaste-fleet" / "hooks"
    hooks.mkdir()
    (home / ".gitconfig").write_text(f"[core]\n\thooksPath = {hooks}\n")
    if hermes_marker:
        marker = home / hermes_marker
        marker.parent.mkdir(parents=True)
        marker.write_text("x\n")
    env = _env(home)
    done = subprocess.run(["bash", str(PRE_COMMIT)], cwd=_repo(tmp, env), env=env,
                          capture_output=True, text=True, timeout=120)
    return f"rc={done.returncode}\n{done.stdout}{done.stderr}"


def test_host_without_hermes_is_not_asked_for_the_plugin(tmp_path):
    output = _pre_commit(tmp_path, "")
    assert MISSING not in output
    # Proof it got past the plugin check: it passed, or stopped at a LATER gate
    # (running the hook directly looks like a bare commit to an agent caller).
    assert output.startswith("rc=0\n") or "BARE COMMIT REFUSED" in output, output


@pytest.mark.parametrize("marker", [".hermes/config.yaml", ".hermes/hermes-agent/pyproject.toml"])
def test_hermes_host_without_the_plugin_is_still_blocked(tmp_path, marker):
    assert MISSING in _pre_commit(tmp_path, marker)


def _post_push(tmp: Path, env_files: dict) -> str:
    """Push one commit recorded as unverified; return what the stub curl received."""
    home = tmp / "home"
    (home / ".steadfaste-fleet" / "state").mkdir(parents=True)
    for rel, channel in env_files.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"TELEGRAM_BOT_TOKEN=test-token\nTELEGRAM_HOME_CHANNEL={channel}\n")
    sent = tmp / "sent.txt"
    stub = tmp / "bin" / "curl"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{sent}"\n')
    stub.chmod(0o755)
    env = _env(home, PATH=f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    repo = _repo(tmp, env)

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               *args], check=True, env=env, capture_output=True,
                              text=True).stdout.strip()

    tree = git("write-tree")
    base = git("commit-tree", tree, "-m", "base")
    head = git("commit-tree", tree, "-p", base, "-m", "unverified")
    (home / ".steadfaste-fleet" / "state" / "no-verify-log.json").write_text(head + "\n")
    subprocess.run(["bash", str(POST_PUSH)], cwd=repo, env=env, check=True, capture_output=True,
                   input=f"refs/heads/main {head} refs/heads/main {base}\n", text=True)
    return sent.read_text() if sent.exists() else ""


def test_notice_uses_the_fleet_env_file(tmp_path):
    assert "chat_id=fleet-chan" in _post_push(tmp_path, {".steadfaste-fleet/.env": "fleet-chan"})


def test_notice_still_reads_the_hermes_env_file(tmp_path):
    assert "chat_id=old-chan" in _post_push(tmp_path, {".hermes/.env": "old-chan"})


def test_notice_names_the_commit(tmp_path):
    sent = _post_push(tmp_path, {".steadfaste-fleet/.env": "fleet-chan"})
    assert re.search(r"Commit [0-9a-f]{10} pushed", sent), sent


def test_fleet_env_file_wins(tmp_path):
    sent = _post_push(tmp_path, {".hermes/.env": "old-chan", ".steadfaste-fleet/.env": "fleet-chan"})
    assert "chat_id=fleet-chan" in sent
    assert "chat_id=old-chan" not in sent


def test_agent_email_domain_is_not_hermes_specific():
    done = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null 2>&1; AGENT_NAME=sample git_author_email', "_",
         str(REPO / "ops" / "scripts" / "install" / "os-config.sh")],
        capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "sample@fleet.local"
