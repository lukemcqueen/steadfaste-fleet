"""fleet-update.sh (plan U1): options first, read-only modes write nothing, the
source resolution, the deploy sentinel, --no-wire and the harness/cron gates.

No full write run happens here: a real deploy reaches system paths (nginx config
dirs, sudo helpers) that no fixture can contain. Write-run behaviour is exercised
up to the FLEET_TEST_FAIL_AT=fleet-update-early point, which sits after the
record + sentinel writes and before any deploy step.
"""
from __future__ import annotations

import re
import shlex

import pytest

from fleet_fixture import BASH32, BASH4, REPO

FLEET_UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"
SRC = FLEET_UPDATE.read_text()


def _interps():
    out = []
    if BASH32:
        out.append(BASH32)
    if BASH4:
        out.append(BASH4)
    return out or ["bash"]


@pytest.mark.parametrize("interp", _interps())
def test_help_exits_0_before_resolution(fleet_env, interp):
    before = fleet_env.snapshot()
    r = fleet_env.run([interp, FLEET_UPDATE, "--help"],
                      extra_env={"FLEET_REPO": str(fleet_env.home / "invalid")})
    assert r.returncode == 0, r.stderr
    assert "Usage: bash fleet-update.sh" in r.stdout and "--no-wire" in r.stdout
    assert fleet_env.snapshot() == before


@pytest.mark.parametrize("interp", _interps())
@pytest.mark.parametrize("bad", ["--bogus", "--dryrun", "extra"])
def test_unknown_option_is_usage_exit_2(fleet_env, interp, bad):
    before = fleet_env.snapshot()
    r = fleet_env.run([interp, FLEET_UPDATE, "--status", bad])
    assert r.returncode == 2
    assert f"unknown option: {bad}" in r.stderr and "Usage" in r.stderr
    assert fleet_env.snapshot() == before


@pytest.mark.parametrize("interp", _interps())
def test_invalid_fleet_repo_is_fatal_and_writes_nothing(fleet_env, interp):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    before = fleet_env.snapshot()
    r = fleet_env.run([interp, clone / "ops/scripts/fleet-update.sh"],
                      extra_env={"FLEET_REPO": str(fleet_env.home / "x")})
    assert r.returncode == 1
    assert "is not a steadfaste-fleet clone" in r.stderr and "unset FLEET_REPO" in r.stderr
    assert fleet_env.snapshot() == before


def _upgrade_fixture(env):
    """A full clone plus a deploy dir from an earlier install (stale files + state)."""
    clone = env.make_clone(env.home / "steadfaste-fleet", full=True)
    tpl = env.deploy / "templates"
    tpl.mkdir(parents=True)
    (tpl / "adversarial-reviewer-prompt.md").write_text("DRIFTED reviewer template\n")
    (env.deploy / "state").mkdir()
    head = env.git("-C", str(clone), "rev-parse", "HEAD").stdout.strip()
    (env.deploy / "state" / "update-commit").write_text(f"{head}\n")
    (env.deploy / "scripts").mkdir()
    (env.deploy / "scripts" / "fleet-update.sh").write_text("#!/bin/bash\necho old\n")
    return clone


@pytest.mark.parametrize("interp", _interps())
@pytest.mark.parametrize("entry_point", ["update", "dogfood"])
def test_automated_sync_never_rebases_the_permanent_checkout(fleet_env, interp, entry_point):
    clone = _upgrade_fixture(fleet_env)
    origin = fleet_env.tmp / "origin.git"

    def source_git(*args):
        result = fleet_env.git("-C", str(clone), *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    assert fleet_env.git("init", "--bare", "-b", "main", str(origin)).returncode == 0
    source_git("remote", "set-url", "origin", str(origin))
    source_git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    local_branch = source_git("symbolic-ref", "--short", "HEAD")
    source_git("switch", "-c", "fixture-upstream")
    (clone / "upstream.txt").write_text("remote commit\n")
    source_git("add", "upstream.txt")
    source_git("commit", "-m", "remote commit")
    upstream = source_git("rev-parse", "HEAD")
    source_git("push", "origin", "HEAD:refs/heads/main")
    source_git("switch", local_branch)
    (clone / "local.txt").write_text("local commit\n")
    source_git("add", "local.txt")
    deployed = fleet_env.tmp / "dogfood-deploy-attempted"
    if entry_point == "dogfood":
        # The production authorization uses the account database when getent is available.
        fleet_env.stub("getent", f"printf '%s\\n' {shlex.quote(f'fixture:x:1:1::{fleet_env.home}:/bin/bash')}")
        (clone / "docs/fleet-committers.txt").write_text(f"{fleet_env.home} full\n")
        (clone / "ops/scripts/fleet-update.sh").write_text(
            f"#!/bin/bash\ntouch {shlex.quote(str(deployed))}\nexit 3\n")
        source_git("add", "docs/fleet-committers.txt", "ops/scripts/fleet-update.sh")
    source_git("commit", "-m", "local commit")
    local = source_git("rev-parse", "HEAD")

    # Stop the old fallback before it can enter a deploy from this fixture.
    marker = fleet_env.tmp / "rebase-attempted"
    hooks = fleet_env.tmp / "fixture-hooks"
    hooks.mkdir()
    pre_rebase = hooks / "pre-rebase"
    pre_rebase.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 1\n")
    pre_rebase.chmod(0o755)
    source_git("config", "core.hooksPath", str(hooks))

    # A push can itself update origin/main. Prove each command fetches it anew.
    source_git("update-ref", "-d", "refs/remotes/origin/main")
    missing = fleet_env.git("-C", str(clone), "show-ref", "--verify", "--quiet", "refs/remotes/origin/main",
                            check=False)
    assert missing.returncode == 1, missing.stderr
    if entry_point == "update":
        command = [interp, clone / "ops/scripts/fleet-update.sh", "--delta"]
    else:
        command = [interp, clone / "ops/scripts/fleet-dogfood.sh"]
    result = fleet_env.run(command, extra_env={"FLEET_REPO": str(clone)}, timeout=120)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not marker.exists(), result.stdout + result.stderr
    assert not deployed.exists(), result.stdout + result.stderr
    assert "cannot fast-forward" in result.stdout + result.stderr
    assert source_git("rev-parse", "refs/remotes/origin/main") == upstream
    assert source_git("rev-parse", "HEAD") == local
    assert (fleet_env.deploy / "templates/adversarial-reviewer-prompt.md").read_text() == "DRIFTED reviewer template\n"


@pytest.mark.parametrize("interp", _interps())
@pytest.mark.parametrize("mode", ["--status", "--dry-run", "--dry-run --delta", "--print-deploy-map"])
def test_read_only_modes_write_nothing(fleet_env, interp, mode):
    clone = _upgrade_fixture(fleet_env)
    before = fleet_env.snapshot()
    r = fleet_env.run([interp, clone / "ops/scripts/fleet-update.sh", *mode.split()],
                      extra_env={"FLEET_REPO": str(clone)}, timeout=600)
    assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    after = fleet_env.snapshot()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert changed == [], f"{mode} wrote: {changed[:20]}"
    if mode == "--dry-run":
        # §7: the drifted reviewer template is REPORTED, not restored.
        assert "would copy: adversarial-reviewer-prompt.md" in r.stdout
        assert "DRY RUN — no files were actually modified." in r.stdout
    if mode == "--print-deploy-map":
        rows = [line.split("\t") for line in r.stdout.splitlines() if line and not line.startswith("#")]
        assert all(len(row) == 2 and all(row) for row in rows)
        assert any(source == "ops/scripts/fleet-update.sh" for source, _ in rows)


@pytest.mark.parametrize("interp", _interps())
def test_plan_reads_the_exact_detached_registry_without_writing(fleet_env, interp):
    clone = _upgrade_fixture(fleet_env)
    updater = clone / "ops/scripts/fleet-update.sh"
    original = updater.read_text()
    anchor = 'register "ops/scripts/fleet-update.sh"'

    def registry_with(name):
        source = f"ops/scripts/{name}.sh"
        (clone / source).write_text("#!/bin/bash\n")
        registration = f'register "{source}" "${{FLEET_DEPLOY_HOME}}/scripts/{name}.sh"\n'
        updater.write_text(original.replace(anchor, registration + anchor, 1))
        fleet_env.git("-C", str(clone), "add", source, str(updater))
        result = fleet_env.git("-C", str(clone), "commit", "-m", f"fixture: register {name}")
        assert result.returncode == 0, result.stderr

    registry_with("candidate-only")
    tip = fleet_env.git("-C", str(clone), "rev-parse", "HEAD").stdout.strip()
    fleet_env.git("-C", str(clone), "update-ref", "refs/remotes/origin/main", tip)
    detached = fleet_env.tmp / "detached"
    result = fleet_env.git("-C", str(clone), "worktree", "add", "--detach", str(detached), tip)
    assert result.returncode == 0, result.stderr
    registry_with("canonical-only")
    before = fleet_env.snapshot()
    planned = fleet_env.run([interp, detached / "ops/scripts/fleet-update.sh", f"--pinned-tip={tip}",
                             "--print-deploy-map"], extra_env={"FLEET_REPO": str(clone)})
    assert planned.returncode == 0, planned.stderr
    sources = {line.split("\t", 1)[0] for line in planned.stdout.splitlines() if "\t" in line}
    assert "ops/scripts/candidate-only.sh" in sources
    assert "ops/scripts/canonical-only.sh" not in sources
    assert fleet_env.snapshot() == before


@pytest.mark.parametrize("interp", _interps())
def test_write_run_records_source_and_sentinel_before_any_deploy(fleet_env, interp):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    r = fleet_env.run([interp, clone / "ops/scripts/fleet-update.sh"],
                      extra_env={"FLEET_TEST_FAIL_AT": "fleet-update-early"}, timeout=300)
    assert r.returncode == 1 and "simulated failure" in r.stderr
    st = fleet_env.deploy / "state"
    assert (st / "source-dir").read_text().strip() == str(clone)
    assert (st / "source-dir.install").read_text().strip() == str(clone)
    assert (fleet_env.deploy / ".steadfaste-deploy").is_file()
    deployed = sorted(str(p.relative_to(fleet_env.deploy)) for p in fleet_env.deploy.rglob("*")
                      if p.is_file())
    assert deployed == [".steadfaste-deploy", "state/source-dir", "state/source-dir.install"]
    assert not (clone / ".env").exists(), "consolidate-env must not run before the fail point"


@pytest.mark.parametrize("interp", _interps())
def test_record_present_baseline_absent_is_healed_by_a_write_run(fleet_env, interp):
    x = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    y = fleet_env.make_clone(fleet_env.home / "y")
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    (st / "source-dir").write_text(f"{x}\n")
    r = fleet_env.run([interp, x / "ops/scripts/fleet-update.sh"], timeout=300,
                      extra_env={"FLEET_TEST_FAIL_AT": "fleet-update-early", "FLEET_REPO": str(y)})
    assert "simulated failure" in r.stderr, r.stderr
    assert (st / "source-dir").read_text().strip() == str(x)
    assert (st / "source-dir.install").read_text().strip() == str(x), "baseline copies the record"


@pytest.mark.parametrize("interp", _interps())
def test_repo_dir_invalid_is_ignored_with_a_warning(fleet_env, interp):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    r = fleet_env.run([interp, clone / "ops/scripts/fleet-update.sh", "--status"], timeout=300,
                      extra_env={"REPO_DIR": str(fleet_env.home / "nope")})
    assert r.returncode == 0, r.stderr[-2000:]
    assert "ignoring REPO_DIR" in r.stderr
    assert not (fleet_env.deploy / "state" / "source-dir").exists(), "--status records nothing"


# ── structure: the gates that a full run would exercise ─────────────────────

def _main_body():
    return SRC[SRC.index("main() {"):]


def test_harness_loop_wires_only_allowed_harnesses():
    body = _main_body()
    loop = body[body.index("for _harness_pair in"):]
    loop = loop[:loop.index("\n  done\n")]
    pairs = re.findall(r"([a-z-]+|-):(install-[a-z-]+\.sh)", loop)
    assert ("claude-code", "install-claude-governance.sh") in pairs
    assert ("hermes", "install-hermes-mcp.sh") in pairs
    assert dict((i, h) for h, i in pairs)["install-codex-mcp.sh"] == "codex"
    assert ("codex", "install-codex-governance.sh") in pairs
    assert ("opencode", "install-opencode-governance.sh") in pairs
    assert 'fleet_harness_allowed "$_harness_name"' in loop
    assert "skipped (opted out" in loop
    assert "$NO_WIRE && break" in loop


def test_hermes_crons_gate_is_allowed_and_invocable():
    body = _main_body()
    gate = body[body.index("_HERMES_CRONS=false"):body.index('_cm="${FLEET_DEPLOY_HOME}/scripts/manage/cron_manifest.py"')]
    assert "fleet_harness_allowed hermes" in gate and "fleet_cli hermes" in gate
    assert "skipped (opted out" in gate
    assert "$NO_WIRE" in gate
    rest = body[body.index("_HERMES_CRONS=false"):]
    assert "command -v hermes &>/dev/null; then\n    FLEET_DEPLOY_HOME" not in rest
    assert rest.count("$_HERMES_CRONS") >= 3


def test_no_wire_skips_pins_and_hooks():
    body = _main_body()
    i = body.index("if $NO_WIRE; then\n    info \"--no-wire: git hook pinning")
    block = body[i:i + 400]
    assert "pin_repos_with_own_hooks" in block and "install_precommit_hook" in block


def test_options_are_parsed_before_the_version_check_and_any_side_effect():
    parse = SRC.index('for arg in "$@"; do')
    assert parse < SRC.index("BASH_VERSINFO[0]")
    assert parse < SRC.index("fleet_resolve_source_dir update")
    assert parse < SRC.index("consolidate-env.sh")
    assert SRC.count('for arg in "$@"; do') == 1, "one option parser"


def test_fixture_clone_is_the_working_tree(fleet_env):
    """The FLEET_TEST_CLONE_URL repo is built from the CURRENT working-tree files."""
    clone = fleet_env.make_clone(fleet_env.home / "c", full=True)
    for rel in ("ops/install/install.sh", "ops/scripts/fleet-update.sh",
                "ops/scripts/install/paths.inc.sh"):
        assert (clone / rel).read_bytes() == (REPO / rel).read_bytes(), rel
