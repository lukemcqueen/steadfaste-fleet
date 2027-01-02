"""install.sh (plan I0, I1, I2/I3 failure semantics, I2b, --check) and the inline
pre-clone block's equality with paths.inc.sh / prereqs.inc.sh.

Nothing here runs the host stack or a real deploy: a deploy is either stopped at
FLEET_TEST_FAIL_AT=fleet-update-early (the real fleet-update.sh) or replaced by the
fixture's stub deploy; the host stack only ever meets FLEET_TEST_FAIL_AT=host-stack
or is never reached. Every doctor run hits the fixture's deployed doctor stub.
"""
from __future__ import annotations

import re
import subprocess

import pytest

from fleet_fixture import BASH32, BASH4, INSTALL, REPO, needs_bash32

INSTALL_SH = REPO / "ops" / "install" / "install.sh"
SRC = INSTALL_SH.read_text()
BLOCK = re.search(r"^# >>> fleet-inline:pre-clone\n(.*?)^# <<< fleet-inline:pre-clone$", SRC,
                  re.S | re.M).group(1)
GIT_MSG = "git is required — macOS: xcode-select --install; Linux: your package manager"


def _interps():
    return [i for i in (BASH32, BASH4) if i] or ["bash"]


def remote(env, *args, interp="bash", cwd=None, extra_env=None, script=INSTALL_SH):
    """`cat install.sh | bash -s -- args` — BASH_SOURCE[0] is empty: the REMOTE path."""
    with open(script, "rb") as fh:
        return env.run([interp, "-s", "--", *args], stdin=fh, cwd=cwd or env.tmp,
                       extra_env=extra_env)


def marker_clone(env, path, *, current=True, installer_body=None):
    """A minimal source root; `current` adds paths.inc.sh (this contract), and the
    installer is a stub that records its args and whether stdin is /dev/null."""
    env.make_clone(path)
    if current:
        p = path / "ops" / "scripts" / "install"
        p.mkdir(parents=True, exist_ok=True)
        (p / "paths.inc.sh").write_text("# marker\n")
    inst = path / "ops" / "install"
    inst.mkdir(parents=True, exist_ok=True)
    (inst / "install.sh").write_text(installer_body or (
        "#!/bin/bash\n"
        'echo "stub-installer $0 $*" >> "$FLEET_STUB_LOG"\n'
        'python3 -c "import os,sys; sys.exit(0 if os.path.samestat(os.fstat(0), '
        'os.stat(\'/dev/null\')) else 1)" && echo "stdin-devnull yes" >> "$FLEET_STUB_LOG" '
        '|| echo "stdin-devnull no" >> "$FLEET_STUB_LOG"\n'))
    env.git("add", "-A", cwd=path)
    env.git("commit", "-q", "-m", "stub installer", cwd=path)
    return path


def installer_runs(env):
    return [l for l in (env.calls.read_text().splitlines() if env.calls.exists() else [])
            if l.startswith("stub-installer ")]


# ── I0 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("interp", _interps())
def test_piped_install_is_remote_whatever_the_cwd(fleet_env, interp):
    plain = fleet_env.tmp / "plain"
    plain.mkdir()
    valid = fleet_env.make_clone(fleet_env.tmp / "elsewhere" / "steadfaste-fleet", full=True)
    for cwd in (plain, valid, valid / "ops" / "install"):
        before = fleet_env.snapshot()
        r = remote(fleet_env, "--check", interp=interp, cwd=cwd)
        assert r.returncode == 0, r.stderr
        assert "Remote install" in r.stdout and "check: would clone" in r.stdout
        assert str(fleet_env.home / "steadfaste-fleet") in r.stdout
        assert fleet_env.snapshot() == before


@pytest.mark.parametrize("argv", [["bash", "install.sh", "--check"],
                                  ["bash", "./install.sh", "--check"]])
def test_relative_invocation_from_ops_install_is_local(fleet_env, argv):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    before = fleet_env.snapshot()
    r = fleet_env.run(argv, cwd=clone / "ops" / "install")
    assert r.returncode == 0, r.stderr
    assert "Remote install" not in r.stdout
    assert "Prerequisites Check" in r.stdout and str(clone) in r.stdout
    assert fleet_env.snapshot() == before, "--check writes nothing"


def test_cloned_install_sh_is_byte_identical_to_the_worktree(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "c", full=True)
    assert (clone / "ops/install/install.sh").read_bytes() == INSTALL_SH.read_bytes()


# ── inline copies == helpers (behavioural equality) ─────────────────────────

def _block_file(env):
    f = env.tmp / "preclone.sh"
    f.write_text(BLOCK)
    return f


def _both(env, inline_call, helper_call, **kw):
    blk = _block_file(env)
    a = env.bash(f'. "{blk}"; {inline_call}', **kw)
    b = env.bash(f'. "$INSTALL/prereqs.inc.sh"; {helper_call}', **kw)
    return a, b


def _same(a, b):
    assert (a.returncode, a.stdout, a.stderr) == (b.returncode, b.stdout, b.stderr)


@pytest.mark.parametrize("interp", _interps())
def test_inline_path_functions_equal_paths_inc(fleet_env, interp):
    h = fleet_env.home
    clone = fleet_env.make_clone(h / "steadfaste-fleet")
    inside = fleet_env.make_clone(fleet_env.deploy / "x" / "steadfaste-fleet")
    real = fleet_env.tmp / "real"
    real.mkdir()
    (fleet_env.tmp / "link").symlink_to(real)
    paths = ["rel/x", "", "/", f"{h}/a/../b", f"{h}/./b", f"{h}/", f"{fleet_env.tmp}/link/n/x/",
             str(clone), str(inside), str(fleet_env.deploy), str(h), f"{h}/nope", str(real)]
    for p in paths:
        _same(*_both(fleet_env, f'_ic_abs "{p}"', f'fleet_abs "{p}"', interp=interp))
        _same(*_both(fleet_env, f'_ic_is_source_root "{p}"', f'fleet_is_source_root "{p}"',
                     interp=interp))
        for q in (str(h), str(fleet_env.deploy), "/", p):
            _same(*_both(fleet_env, f'_ic_path_inside "{p}" "{q}"',
                         f'fleet_path_inside "{p}" "{q}"', interp=interp))


@pytest.mark.parametrize("fleet_test,value", [("1", ""), ("1", "/tmp/x.git"), ("", "/tmp/x.git"),
                                              ("0", "/tmp/x.git")])
def test_inline_clone_url_seam_equals_fleet_seam(fleet_env, fleet_test, value):
    env = {"FLEET_TEST": fleet_test, "FLEET_TEST_CLONE_URL": value}
    _same(*_both(fleet_env, "_ic_seam_clone_url", "fleet_seam FLEET_TEST_CLONE_URL",
                 extra_env=env))


@pytest.mark.parametrize("case", ["ok", "git-shim-fails", "git-missing", "py310", "py311",
                                  "py-missing"])
def test_inline_preflight_equals_prereqs(fleet_env, case):
    if case == "git-shim-fails":
        fleet_env.stub("git", rc=1)
    if case == "git-missing":
        fleet_env.stub("git", rc=127)
    if case.startswith("py3"):
        v = f"3.{case[4:]}"
        fleet_env.stub("python3", f'echo "{v}"; exit 0')
    if case == "py-missing":
        fleet_env.stub("python3", rc=127)
    for inline, helper in (("_ic_check_git", "fleet_check_git"),
                           ("_ic_check_python", "fleet_check_python")):
        a, b = _both(fleet_env, inline, helper)
        _same(a, b)
    if case == "git-shim-fails":
        assert a.returncode == 0  # python fine
        assert _both(fleet_env, "_ic_check_git", "fleet_check_git")[0].stderr.strip() == GIT_MSG


def test_inline_block_defines_functions_only():
    body = [l for l in BLOCK.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    top = [l for l in body if not l.startswith((" ", "}")) and not re.match(r"^_[a-z_]+\(\) \{$", l)]
    assert top == [], f"top-level statements in the pre-clone block: {top}"


# ── I1 remote path ──────────────────────────────────────────────────────────

def test_remote_absent_src_is_cloned_and_its_installer_takes_the_local_path(
        fleet_env, source_template):
    fleet_env.stub_doctor()
    # A plain path uses Git's local hardlink shortcut and ignores --depth.
    r = remote(fleet_env, extra_env={"FLEET_TEST_CLONE_URL": source_template.as_uri(),
                                     "FLEET_TEST_FAIL_AT": "fleet-update-early"})
    src = fleet_env.home / "steadfaste-fleet"
    assert (src / ".git").is_dir(), r.stderr[-2000:]
    assert (src / "ops/install/install.sh").read_bytes() == INSTALL_SH.read_bytes()
    # the clone's own installer ran the LOCAL path and stopped at the simulated deploy failure
    assert r.returncode != 0
    assert "deploy (fleet-update.sh --no-wire" in r.stdout + r.stderr
    assert (fleet_env.deploy / "state" / "source-dir").read_text().strip() == str(src)
    assert "SYSTEM VERIFICATION" not in r.stdout, "host stack must not run after a failed deploy"


def test_remote_existing_clone_is_execd_unmodified_with_stdin_devnull(fleet_env):
    src = marker_clone(fleet_env, fleet_env.home / "steadfaste-fleet")
    head = fleet_env.git("-C", str(src), "rev-parse", "HEAD").stdout
    r = remote(fleet_env)
    assert r.returncode == 0, r.stderr
    assert (f"existing clone at {src} — running its installer (this does not upgrade it; "
            "run `fleet update` to upgrade)") in r.stdout
    runs = installer_runs(fleet_env)
    assert len(runs) == 1 and runs[0].strip().endswith(f"{src}/ops/install/install.sh")
    assert "stdin-devnull yes" in fleet_env.calls.read_text()
    assert fleet_env.git("-C", str(src), "rev-parse", "HEAD").stdout == head
    assert fleet_env.git("-C", str(src), "status", "--porcelain").stdout == ""


def test_remote_prefers_valid_git_clone_over_unrelated_home_dir(fleet_env):
    (fleet_env.home / "steadfaste-fleet").mkdir()
    (fleet_env.home / "steadfaste-fleet" / "notes.txt").write_text("unrelated\n")
    g = marker_clone(fleet_env, fleet_env.home / "git" / "steadfaste-fleet")
    r = remote(fleet_env)
    assert r.returncode == 0, r.stderr
    runs = installer_runs(fleet_env)
    assert len(runs) == 1 and str(g) in runs[0]


def test_remote_existing_git_clone_no_record_no_new_clone(fleet_env):
    g = marker_clone(fleet_env, fleet_env.home / "git" / "steadfaste-fleet")
    r = remote(fleet_env)
    assert r.returncode == 0, r.stderr
    assert str(g) in installer_runs(fleet_env)[0]
    assert not (fleet_env.home / "steadfaste-fleet").exists()


def test_remote_unrelated_git_repo_at_src_aborts_without_exec(fleet_env):
    other = fleet_env.home / "steadfaste-fleet"
    other.mkdir()
    fleet_env.git("init", "-q", str(other))
    r = remote(fleet_env)
    assert r.returncode == 1
    assert (f"{other} exists and is not a steadfaste-fleet clone — set FLEET_REPO to another "
            "path") in r.stderr
    assert installer_runs(fleet_env) == []


def test_remote_non_clone_dir_aborts(fleet_env):
    d = fleet_env.home / "steadfaste-fleet"
    d.mkdir()
    r = remote(fleet_env)
    assert r.returncode == 1 and "is not a steadfaste-fleet clone" in r.stderr


@pytest.mark.parametrize("where", ["deploy", "invalid"])
def test_remote_bad_record_is_warned_and_skipped(fleet_env, where):
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    bad = fleet_env.deploy / "x" if where == "deploy" else fleet_env.home / "gone"
    if where == "deploy":
        fleet_env.make_clone(bad)
    (st / "source-dir").write_text(f"{bad}\n")
    before = fleet_env.snapshot()
    r = remote(fleet_env, "--check")
    assert r.returncode == 0, r.stderr
    assert f"ignoring recorded source dir {bad}: not a steadfaste-fleet clone" in r.stderr
    assert f"would clone" in r.stdout and str(fleet_env.home / "steadfaste-fleet") in r.stdout
    assert fleet_env.snapshot() == before


def test_remote_src_deploy_overlap_aborts_creating_nothing(fleet_env):
    before = fleet_env.snapshot()
    r = remote(fleet_env, extra_env={"FLEET_REPO": str(fleet_env.deploy / "src")})
    assert r.returncode == 1 and "overlap" in r.stderr
    assert fleet_env.snapshot() == before
    assert not fleet_env.deploy.exists()


@pytest.mark.parametrize("bad", ["rel/clone", "/x/../y"])
def test_remote_relative_or_dot_fleet_repo_aborts_with_no_writes(fleet_env, bad):
    before = fleet_env.snapshot()
    r = remote(fleet_env, extra_env={"FLEET_REPO": bad})
    assert r.returncode == 1 and "FLEET_REPO must be an absolute path" in r.stderr
    assert fleet_env.snapshot() == before


def test_remote_clone_failure_leaves_no_partial_src(fleet_env):
    src = fleet_env.home / "a" / "b" / "steadfaste-fleet"
    r = remote(fleet_env, extra_env={"FLEET_REPO": str(src),
                                     "FLEET_TEST_CLONE_URL": str(fleet_env.tmp / "no-such.git")})
    assert r.returncode == 1 and "git clone" in r.stderr
    assert not (fleet_env.home / "a").exists(), "parents this run created are removed"


def test_remote_check_writes_nothing(fleet_env):
    before = fleet_env.snapshot()
    r = remote(fleet_env, "--check")
    assert r.returncode == 0 and "nothing was written" in r.stdout
    assert fleet_env.snapshot() == before


def test_remote_preflight_failure_writes_nothing(fleet_env):
    fleet_env.stub("git", rc=1)
    before = fleet_env.snapshot()
    r = remote(fleet_env)
    assert r.returncode == 1 and GIT_MSG in r.stderr
    assert fleet_env.snapshot() == before


def test_remote_predating_clone_aborts_unmodified(fleet_env):
    """A clone built from 053c0ae10 (before this contract): abort, nothing exec'd."""
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", "053c0ae10^{commit}"],
                      capture_output=True).returncode:
        pytest.skip("history lacks 053c0ae10 (shallow or exported checkout)")
    src = fleet_env.home / "steadfaste-fleet"
    src.mkdir()
    arch = subprocess.run(["git", "-C", str(REPO), "archive", "053c0ae10", "AGENTS.md",
                           "ops/scripts/fleet-update.sh", "ops/install/install.sh"],
                          capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(src)], input=arch, check=True)
    fleet_env.git("init", "-q", str(src))
    fleet_env.git("add", "-A", cwd=src)
    fleet_env.git("commit", "-q", "-m", "053c0ae10 snapshot", cwd=src)
    before = fleet_env.snapshot(src)
    r = remote(fleet_env)
    assert r.returncode == 1
    assert (f"the clone at {src} is older than this installer — run `git -C {src} pull "
            "--ff-only` and rerun") in r.stderr
    assert fleet_env.snapshot(src) == before


@needs_bash32
def test_remote_to_local_under_bash32_with_a_bash4_present(fleet_env, source_template):
    """I1 → I2 entirely under /bin/bash 3.2 (the fleet-update.sh re-exec needs bash 4)."""
    assert BASH4, "a bash >= 4 must exist for fleet-update.sh"
    fleet_env.stub_doctor()
    r = remote(fleet_env, interp=BASH32,
               extra_env={"FLEET_TEST_CLONE_URL": source_template.as_uri(),
                          "FLEET_TEST_FAIL_AT": "fleet-update-early",
                          "FLEET_BASH4_CANDIDATES": BASH4})
    out = r.stdout + r.stderr
    assert "unbound variable" not in out and "syntax error" not in out, out[-3000:]
    assert (fleet_env.home / "steadfaste-fleet/.git").is_dir(), r.stderr[-2000:]
    assert "simulated failure" in r.stderr and "deploy (fleet-update.sh --no-wire" in out


# ── I2/I3 failure semantics under install.sh ─────────────────────────────────

def test_install_sh_deploy_failure_early_skips_host_stack_and_wiring(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub("claude")
    fleet_env.stub_doctor()
    r = fleet_env.run(["bash", clone / "ops/install/install.sh"], timeout=600,
                      extra_env={"FLEET_TEST_FAIL_AT": "fleet-update-early"})
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "install finished with failures: deploy (fleet-update.sh --no-wire" in out
    assert "SYSTEM VERIFICATION" not in out and fleet_env.calls_of("ollama") == []
    assert fleet_env.calls_of("claude") == [], "nothing is wired after a failed deploy"
    assert any(l.startswith("doctor") for l in fleet_env.calls.read_text().splitlines()), \
        "the doctor still runs"


def test_install_sh_deploy_failure_late_skips_host_stack_and_wiring(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub_deploy(clone)
    fleet_env.stub("claude")
    r = fleet_env.run(["bash", clone / "ops/install/install.sh"], timeout=600,
                      extra_env={"FLEET_TEST_FAIL_AT": "fleet-update-late"})
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "deploy (fleet-update.sh --no-wire, rc=1)" in out
    assert "SYSTEM VERIFICATION" not in out and fleet_env.calls_of("claude") == []


def test_install_sh_host_stack_failure_is_captured_and_wiring_still_runs(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub_deploy(clone)
    fleet_env.stub("claude")
    r = fleet_env.run(["bash", clone / "ops/install/install.sh"], timeout=600,
                      extra_env={"FLEET_TEST_FAIL_AT": "host-stack"})
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "install finished with failures: host stack (rc=1)" in out
    assert "fleet install: done" in out and fleet_env.calls_of("claude") != []
    assert fleet_env.calls_of("ollama") == [] and "SYSTEM VERIFICATION" not in out


def test_install_sh_unknown_option_exit_2(fleet_env):
    for argv in (["bash", INSTALL_SH, "--bogus"], ["bash", "-s", "--", "--bogus"]):
        kw = {"stdin": open(INSTALL_SH, "rb")} if "-s" in argv else {}
        r = fleet_env.run(argv, **kw)
        assert r.returncode == 2 and "unknown option: --bogus" in r.stderr


def test_install_sh_check_reports_without_prompting_or_brew(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub("brew")
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", clone / "ops/install/install.sh", "--check"],
                      extra_env={"FLEET_ASSUME_YES": "1",
                                 "FLEET_BASH4_CANDIDATES": str(fleet_env.tmp / "none")})
    assert r.returncode == 1 and "bash >= 4 is required" in r.stderr
    assert fleet_env.calls_of("brew") == []
    assert fleet_env.snapshot() == before


def test_install_sh_local_zip_download_is_refused_with_no_writes(fleet_env, source_template):
    z = fleet_env.home / "steadfaste-fleet-main"
    subprocess.run(["cp", "-R", str(source_template), str(z)], check=True)
    subprocess.run(["rm", "-rf", str(z / ".git")], check=True)
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", z / "ops/install/install.sh"])
    assert r.returncode == 1
    assert ("this is not a git clone — install with: git clone "
            "https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet "
            "(a ZIP download is not supported)") in r.stderr
    assert fleet_env.snapshot() == before


# ── I2b: bash 3.2 ───────────────────────────────────────────────────────────

@needs_bash32
def test_bash32_parses_and_rejects_unknown_option(fleet_env):
    assert subprocess.run([BASH32, "-n", str(INSTALL_SH)]).returncode == 0
    r = fleet_env.run([BASH32, INSTALL_SH, "--nope"])
    assert r.returncode == 2
    v = fleet_env.run([BASH32, "-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'])
    assert v.stdout.strip() == "3.2"


def test_no_hermes_first_warning_and_no_inline_heredoc_scripts():
    assert "Install it first: https://hermes-agent" not in SRC
    for tag in ("HEARTBEAT", "SEND_LEARNING", "M2BPY", "BOOTSTRAP", "BUDGET"):
        assert f"<<'{tag}'" not in SRC, tag
    assert "FLEET_REPO_DIR" not in SRC
    # no download of this repo's files after the clone (Homebrew's installer is fine)
    assert not re.search(r"raw\.githubusercontent\.com/[^/\s]+/steadfaste-fleet",
                         SRC.split("# <<< fleet-inline")[1])
    assert "steadfaste-fleet/plugins/mycortex-command" not in SRC.replace(
        "${REPO_ROOT}/plugins/mycortex-command", "")
    for wiring in ("hermes mcp add", "install-crons.sh\"", "install-score-hook.sh\"",
                   "install-fleet-update-cron.sh\""):
        assert wiring not in SRC, f"{wiring}: hooks/crons/MCP come only from `fleet install`"
    assert SRC.rstrip().endswith('main "$@"')
