"""A throwaway home whose steadfaste-fleet is a small git repo with one unpushed commit, to drive the pre-push hook in.

Driving the hook on the real checkout made the answer depend on what happened to be unpushed there: nothing to judge
right after a push, a sanctioned exception for a blocklist commit, no lock to copy on a host without a session.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


class HookHome:
    def __init__(self, base, changed="mcp-servers/loop-gov-mcp.py"):
        self.home = Path(base)
        self.repo = self.home / "steadfaste-fleet"
        self.state = self.home / "state"
        self.state.mkdir(parents=True)
        self.hooks = self.home / ".steadfaste-fleet" / "hooks"
        self.hooks.mkdir(parents=True)
        for name in ("pre-commit", "post-commit", "post-merge"):   # the hook first asks whether hooks are installed
            (self.hooks / name).write_text("# Git hook stand-in\n")
        shutil.copytree(REPO / "ops/scripts/lib", self.repo / "ops/scripts/lib",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.git("init", "-q", "-b", "main")
        self._commit(changed, "v = 1\n", "seed")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self._commit(changed, "v = 2\n", "a change nobody has pushed")
        self.tip = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c",
                               f"core.hooksPath={self.home}/none", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def _commit(self, rel, text, message):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def lock(self):
        (self.state / ".governance-stand-in.json").write_text(json.dumps({"repo_slug": self.repo.name}))

    def run_hook(self):
        """The hook of THIS checkout, not a deployed copy."""
        env = dict(os.environ, HOME=str(self.home), GOVERNANCE_STATE_DIR=str(self.state), GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=str(self.hooks))
        return subprocess.run(["bash", str(REPO / "ops/scripts/pre-push-pull")], cwd=self.repo, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
