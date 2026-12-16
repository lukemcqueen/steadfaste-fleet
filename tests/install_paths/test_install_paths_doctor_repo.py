"""Doctor repo discovery (cycle 11920 phase C): never the current directory; the
persisted source dir (written by `fleet install` and every fleet-update.sh write run)
first, through the ONE resolver; a candidate counts only when it is a fleet repo;
nothing found → the repo-bound checks SKIP with the fix `fleet install`."""
from __future__ import annotations

import json
import shutil

import pytest

from fleet_fixture import REPO

PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from fleet_doctor import config, cli\n"
    "from fleet_doctor.results import Results\n"
    "r = Results(); r.json_mode = True\n"
    "cli._repo_guard(cli.check_repo)(r)\n"
    "print(json.dumps({'repo': str(config.FLEET_REPO), 'found': config.FLEET_REPO_FOUND,\n"
    "                  'why': config.FLEET_REPO_WHY, 'rows': r.checks}))\n"
)


@pytest.fixture
def doctor_copy(fleet_env):
    """ops/scripts copied OUTSIDE any clone, so the resolver's script-relative walk-up
    cannot land on this worktree."""
    dst = fleet_env.tmp / "copy" / "ops" / "scripts"
    shutil.copytree(REPO / "ops" / "scripts", dst,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return dst / "manage"


def probe(env, manage, cwd, **extra):
    r = env.run(["python3", "-c", PROBE, manage], cwd=cwd, extra_env=extra)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def fleet_repo(env, path):
    clone = env.make_clone(path)
    (clone / "mcp-servers").mkdir()
    return clone


def lookalike(env):
    """A directory with an AGENTS.md — what the old discovery adopted from the cwd."""
    d = env.tmp / "elsewhere"
    d.mkdir()
    (d / "AGENTS.md").write_text("# someone else's repo\n")
    return d


def record(env, clone):
    st = env.deploy / "state"
    st.mkdir(parents=True, exist_ok=True)
    (st / "source-dir").write_text(f"{clone}\n")


def test_persisted_source_dir_wins_over_an_agents_md_cwd(fleet_env, doctor_copy):
    clone = fleet_repo(fleet_env, fleet_env.tmp / "clones" / "fleet")
    record(fleet_env, clone)
    (fleet_env.deploy / "agent.env").write_text("AGENT_NAME=testagent\n")   # no REPO= line
    got = probe(fleet_env, doctor_copy, lookalike(fleet_env))
    assert got["found"] and got["repo"] == str(clone.resolve()), got


def test_no_candidate_skips_repo_checks_with_fleet_install(fleet_env, doctor_copy):
    got = probe(fleet_env, doctor_copy, lookalike(fleet_env))
    assert got["found"] is False
    assert str(fleet_env.tmp / "elsewhere") not in got["repo"], "never the cwd"
    rows = got["rows"]
    assert rows and all(r["status"] == "SKIP" for r in rows), rows
    assert "fleet install" in rows[0]["fix"]


def test_fleet_repo_pointing_at_a_non_fleet_dir_is_rejected(fleet_env, doctor_copy):
    other = lookalike(fleet_env)
    got = probe(fleet_env, doctor_copy, other, FLEET_REPO=str(other))
    assert got["found"] is False and "not a steadfaste-fleet clone" in got["why"], got


def test_a_clone_without_mcp_servers_is_not_a_fleet_repo(fleet_env, doctor_copy):
    clone = fleet_env.make_clone(fleet_env.tmp / "clones" / "half")     # no mcp-servers/
    record(fleet_env, clone)
    got = probe(fleet_env, doctor_copy, fleet_env.tmp)
    assert got["found"] is False, got


def test_fleet_install_records_the_source_dir(fleet_env):
    """An existing host without a record gets one from its next `fleet install`."""
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub_deploy(clone)
    assert fleet_env.run(["bash", clone / "ops/scripts/fleet-update.sh"]).returncode == 0
    rec = fleet_env.deploy / "state" / "source-dir"
    rec.unlink(missing_ok=True)
    (fleet_env.deploy / "state" / "source-dir.install").unlink(missing_ok=True)
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "install"], timeout=600)
    assert rec.read_text().strip() == str(clone.resolve()), r.stdout[-2000:] + r.stderr[-2000:]
    assert (fleet_env.deploy / "state" / "source-dir.install").is_file()
