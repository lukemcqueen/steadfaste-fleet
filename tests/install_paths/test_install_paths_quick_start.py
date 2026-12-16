"""The LOCAL install path (plan I2/I4) through quick-start.sh: record, deploy (the
fixture's stub deploy, or the real fleet-update.sh stopped/refused), `fleet install`,
doctor (the fixture's deployed stub). No host stack here — quick-start has none."""
from __future__ import annotations

import plistlib

import pytest

from fleet_fixture import BASH32, BASH4, REPO, macos_launchd, needs_bash32

QS_REL = "ops/install/quick-start.sh"


def _clone(env, name="steadfaste-fleet", *, stub=True):
    clone = env.make_clone(env.home / name, full=True)
    if stub:
        env.stub_deploy(clone)
    return clone


def _registers(out: str) -> list[str]:
    return [l.strip()[len("register: "):] for l in out.splitlines()
            if l.strip().startswith("register: ")]


def test_successful_install_records_deploys_wires_each_register_once(fleet_env):
    clone = _clone(fleet_env)
    fleet_env.stub("claude")
    r = fleet_env.run(["bash", clone / QS_REL], timeout=600)
    assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    st = fleet_env.deploy / "state"
    assert (st / "source-dir").read_text().strip() == str(clone)
    assert (st / "source-dir.install").read_text().strip() == str(clone)
    assert [l for l in fleet_env.calls.read_text().splitlines()
            if l.startswith("fleet-update-stub")] == ["fleet-update-stub --no-wire"]
    regs = _registers(r.stdout)
    assert regs == ["ops/scripts/install/install-claude-mcp.sh",
                    "ops/scripts/install/install-claude-governance.sh"], regs
    assert "doctor --quiet" in fleet_env.calls.read_text()
    assert "install complete" in r.stdout


def test_install_with_stdin_closed_completes(fleet_env):
    clone = _clone(fleet_env)
    r = fleet_env.run(["bash", "-c", f'exec 0<&-; bash "{clone / QS_REL}"'], timeout=600)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert "install complete" in r.stdout


def test_inherited_invalid_fleet_repo_is_overridden(fleet_env):
    y = _clone(fleet_env, "y")
    r = fleet_env.run(["bash", y / QS_REL], timeout=600,
                      extra_env={"FLEET_REPO": str(fleet_env.home / "invalid")})
    assert r.returncode == 0, r.stderr[-2000:]
    st = fleet_env.deploy / "state"
    assert (st / "source-dir").read_text().strip() == str(y)
    assert (st / "source-dir.install").read_text().strip() == str(y)


@macos_launchd
def test_reinstall_from_y_repoints_record_baseline_and_update_job(fleet_env):
    x = _clone(fleet_env, "x")
    y = _clone(fleet_env, "y")
    assert fleet_env.run(["bash", x / QS_REL], timeout=600).returncode == 0
    plist = fleet_env.home / "Library/LaunchAgents/com.fleet.update.plist"
    assert plistlib.loads(plist.read_bytes())["EnvironmentVariables"]["FLEET_REPO"] == str(x)
    r = fleet_env.run(["bash", y / QS_REL], timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    st = fleet_env.deploy / "state"
    assert (st / "source-dir").read_text().strip() == str(y)
    assert (st / "source-dir.install").read_text().strip() == str(y)
    job_repo = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]["FLEET_REPO"]
    assert job_repo == str(y)
    # Simulated cron run: the update job's environment resolves (and would deploy) Y.
    if BASH4:
        cron = fleet_env.run([BASH4, REPO / "ops/scripts/fleet-update.sh", "--status"],
                             extra_env={"FLEET_REPO": job_repo}, timeout=600)
        y_head = fleet_env.git("-C", str(y), "rev-parse", "HEAD").stdout.strip()
        assert cron.returncode == 0, cron.stderr[-2000:]
        assert f"Repo HEAD:   {y_head}" in cron.stdout


def test_stale_record_reinstall_succeeds(fleet_env):
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    (st / "source-dir").write_text(f"{fleet_env.home / 'moved-away'}\n")
    clone = _clone(fleet_env)
    r = fleet_env.run(["bash", clone / QS_REL], timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    assert (st / "source-dir").read_text().strip() == str(clone)


def test_root_inside_deploy_dir_aborts_with_no_writes(fleet_env):
    inside = fleet_env.make_clone(fleet_env.deploy / "src" / "steadfaste-fleet", full=True)
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", inside / QS_REL])
    assert r.returncode == 1 and "is not a usable steadfaste-fleet clone" in r.stderr
    assert fleet_env.snapshot() == before


def test_worktree_install_is_refused_nothing_wired(fleet_env):
    """Operator deviation from I2: fleet-update.sh never deploys from a git worktree
    (an unreviewed branch is never deployed). The install fails at the deploy step
    with that guard's message; nothing is wired."""
    main = _clone(fleet_env, stub=False)
    wt = fleet_env.home / "wt"
    fleet_env.git("-C", str(main), "worktree", "add", "-q", str(wt))
    fleet_env.stub("claude")
    fleet_env.stub_doctor()
    r = fleet_env.run(["bash", wt / QS_REL], timeout=900)
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert f"Refusing to deploy from a git worktree: {wt}" in out
    assert "install finished with failures: deploy (fleet-update.sh --no-wire" in out
    assert fleet_env.calls_of("claude") == []
    assert not (fleet_env.home / "Library/LaunchAgents/com.fleet.update.plist").exists()


def test_scanned_repo_is_pinned_before_any_update(fleet_env):
    repo = fleet_env.scan_root / "proj"
    fleet_env.git("init", "-q", str(repo))
    hook = repo / ".git" / "hooks" / "post-receive"
    hook.write_text("#!/bin/sh\necho own\n")
    hook.chmod(0o755)
    clone = _clone(fleet_env)
    r = fleet_env.run(["bash", clone / QS_REL], timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    pinned = fleet_env.git("-C", str(repo), "config", "--local", "core.hooksPath").stdout.strip()
    assert pinned.endswith("proj/.git/hooks")


def test_check_is_preflight_only_and_never_runs_brew(fleet_env):
    clone = _clone(fleet_env)
    fleet_env.stub("brew")
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", clone / QS_REL, "--check"],
                      extra_env={"FLEET_ASSUME_YES": "1",
                                 "FLEET_BASH4_CANDIDATES": str(fleet_env.tmp / "none")})
    assert r.returncode == 1 and "bash >= 4 is required" in r.stderr
    assert fleet_env.calls_of("brew") == []
    assert fleet_env.snapshot() == before


def test_unknown_option_exit_2(fleet_env):
    r = fleet_env.run(["bash", REPO / QS_REL, "--nope"])
    assert r.returncode == 2 and "unknown option: --nope" in r.stderr


@needs_bash32
def test_full_local_install_under_bash32(fleet_env):
    v = fleet_env.run([BASH32, "-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'])
    assert v.stdout.strip() == "3.2"
    clone = _clone(fleet_env)
    fleet_env.stub("claude")
    r = fleet_env.run([BASH32, clone / QS_REL], timeout=600,
                      extra_env={"FLEET_BASH4_CANDIDATES": BASH4 or ""})
    assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    assert "install complete" in r.stdout
    assert r.stderr.count("unbound variable") == 0


@needs_bash32
@pytest.mark.parametrize("script", ["ops/install/quick-start.sh", "ops/install/install.sh",
                                    "ops/scripts/install/uninstall.sh"])
def test_unknown_option_under_bash32(fleet_env, script):
    r = fleet_env.run([BASH32, REPO / script, "--definitely-not"])
    assert r.returncode == 2, r.stderr
