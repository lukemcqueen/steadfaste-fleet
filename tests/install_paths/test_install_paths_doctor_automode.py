"""Doctor check claude_automode_scope: user-scope Claude Code auto-mode rules name no
specific repo. Read-only, never auto-fixed. Temp HOME only (the fleet fixture)."""
from __future__ import annotations

import json

from fleet_fixture import REPO

MANAGE = REPO / "ops" / "scripts" / "manage"
RUN = (
    "import json, sys\n"
    f"sys.path.insert(0, {str(MANAGE)!r})\n"
    "from fleet_doctor import checks as C\n"
    "class R:\n"
    "    def __init__(self): self.rows = []\n"
    "    def add(self, n, s, d='', f=''): self.rows.append([n, s, d, f])\n"
    "r = R(); C.check_claude_automode_scope(r); print(json.dumps(r.rows))\n"
)


def run(env):
    before = env.snapshot()
    r = env.run(["python3", "-c", RUN])
    assert r.returncode == 0, r.stderr[-2000:]
    assert env.snapshot() == before, "the check never writes"
    rows = json.loads(r.stdout.strip().splitlines()[-1])
    assert len(rows) == 1
    return rows[0]


def settings(env, data):
    p = env.home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))
    return p


def test_repo_path_at_user_scope_warns_with_the_runbook_fix(fleet_env):
    settings(fleet_env, {"autoMode": {"environment": [
        "**Trusted repo**: /Users/someone/steadfaste-fleet and its remote",
        "**Organization**: None configured"]}})
    name, status, detail, fix = run(fleet_env)
    assert status == "WARN" and "/Users/someone/steadfaste-fleet" in detail
    assert ".claude/settings.local.json" in fix and "repo-neutral" in fix
    assert "Claude Code auto-mode rules: keep repo specifics in project scope" in fix


def test_remote_at_user_scope_warns(fleet_env):
    settings(fleet_env, {"autoMode": {"environment": [
        "**Source control**: github.com:some-owner/steadfaste-fleet.git only"]}})
    assert run(fleet_env)[1] == "WARN"


def test_neutral_entries_pass(fleet_env):
    settings(fleet_env, {"autoMode": {"environment": [
        "**Organization**: None configured",
        "**Secrets management**: local .env files; patterns *.env, **/credentials*",
        "**Trusted repo**: the git repository the agent started in"]}})
    assert run(fleet_env)[1] == "PASS"


def test_no_file_or_no_automode_skips(fleet_env):
    assert run(fleet_env)[1] == "SKIP"
    settings(fleet_env, {"theme": "dark"})
    assert run(fleet_env)[1] == "SKIP"


def test_the_runbook_section_exists():
    text = (REPO / "docs/runbooks/agent-fleet-update.md").read_text()
    assert "## Claude Code auto-mode rules: keep repo specifics in project scope" in text


def test_the_check_is_registered_and_never_fixed():
    cli = (MANAGE / "fleet_doctor" / "cli.py").read_text()
    assert "check_claude_automode_scope," in cli
    fix = (MANAGE / "fleet_doctor" / "fix.py").read_text()
    assert "automode" not in fix.lower()
