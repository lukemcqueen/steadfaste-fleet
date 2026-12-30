"""The ONE fixture every install-paths test runs through (plan §8).

Safety contract — a test here must never touch the real host:
  * FLEET_TEST=1; HOME, GIT_CONFIG_GLOBAL, FLEET_DEPLOY_HOME and every
    FLEET_SCAN_ROOTS entry lie under tmp_path (asserted, not assumed);
  * stub binaries (crontab, launchctl, systemctl — and claude, codex, hermes,
    brew, pi, opencode on request) come FIRST on PATH, and the rest of PATH is a
    tmp dir of chosen tools + the OS dirs, so no real harness CLI (Homebrew's
    /opt/homebrew/bin, ~/.local/bin) is reachable;
  * MCP_CLI_FALLBACK_DIRS is empty, so fleet_cli/resolve_cli search PATH + $HOME
    only;
  * no network: FLEET_TEST_CLONE_URL is a tmp git repo built from the CURRENT
    working-tree files (uncommitted changes included).

Every stub appends "<name> <args>" to stub-calls.log; crontab keeps its table
in a tmp file.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALL = REPO / "ops" / "scripts" / "install"
# sudo, the lock helper and the host-stack tools are ALWAYS stubbed: no test may reach them.
STUB_ALWAYS = ("crontab", "launchctl", "systemctl", "sudo", "hermes-plugin-lock", "ollama",
               "docker", "nginx")
STUB_OPTIONAL = ("claude", "codex", "hermes", "brew", "pi", "opencode")


def _bash3() -> str | None:
    """/bin/bash when it is bash 3.2 (macOS), else None."""
    b = Path("/bin/bash")
    if not b.exists():
        return None
    out = subprocess.run([str(b), "-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'],
                         capture_output=True, text=True).stdout.strip()
    return str(b) if out == "3.2" else None


# A fleet hook copy as the repo-scan matcher recognises it: the exact header line of
# ops/scripts/pre-commit-score (pinned to the source by test_install_paths_repo_scan).
FLEET_HOOK_TEXT = ("#!/usr/bin/env bash\n"
                   "#  pre-commit-score — Git pre-commit hook (secondary logger)\n")

BASH32 = _bash3()
needs_bash32 = pytest.mark.skipif(BASH32 is None, reason="no bash 3.2 here")
macos_launchd = pytest.mark.skipif(sys.platform != "darwin",
                                   reason="asserts the launchd plist; the Linux update job is a cron/systemd entry")


def _bash4() -> str | None:
    for c in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/opt/local/bin/bash",
              shutil.which("bash") or ""):
        if c and Path(c).exists():
            v = subprocess.run([c, "-c", 'echo "${BASH_VERSINFO[0]}"'],
                               capture_output=True, text=True).stdout.strip()
            if v.isdigit() and int(v) >= 4:
                return c
    return None


BASH4 = _bash4()
needs_bash4 = pytest.mark.skipif(BASH4 is None, reason="no bash >= 4 here")


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _working_tree_files() -> list[str]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others",
                          "--exclude-standard"], capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p and (REPO / p).is_file()]


# 1,600 of the repo's 4,300 files that no install reads. Each prepared env and clone below is a copy of the template,
# so they cost a quarter of the run time of these tests.
NOT_INSTALLED = ("docs/evidence/", "tests/")


@pytest.fixture(scope="session")
def source_template(tmp_path_factory):
    """A git repo of the CURRENT working-tree files (copied and committed), less NOT_INSTALLED."""
    dst = tmp_path_factory.mktemp("src-template") / "steadfaste-fleet"
    for rel in _working_tree_files():
        if rel.startswith(NOT_INSTALLED):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, target)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(dst.parent),
           "GIT_CONFIG_GLOBAL": str(dst.parent / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    (dst.parent / "gitconfig").write_text("")
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                ["git", "commit", "-q", "-m", "working tree"]):
        subprocess.run(cmd, cwd=dst, env=env, check=True, capture_output=True)
    yield dst
    # A failed run keeps its base directory; this copy is rebuilt from the working tree, so drop it.
    shutil.rmtree(dst.parent, ignore_errors=True)


class FleetEnv:
    # Service managers model a host where nothing is loaded: a status query says
    # "not loaded / inactive", every other call succeeds. A test that needs a
    # still-running job re-stubs the tool.
    STUB_BODIES = {
        "systemctl": 'case " $* " in *" is-active "*) exit 3 ;; esac',
        "launchctl": 'if [ "${1:-}" = "list" ] && [ -n "${2:-}" ]; then exit 113; fi',
        # A codex with nothing registered answers `mcp list --json` with an empty list;
        # empty output is not JSON, and the adapter rightly treats it as an error.
        "codex": 'if [ "${1:-} ${2:-}" = "mcp list" ]; then echo "[]"; exit 0; fi',
    }

    def __init__(self, tmp: Path, template_factory, *, create: bool = True):
        """create=False describes a tree that is already there (a restored copy of one a
        create=True env built): same paths, same environment, nothing written."""
        self.tmp = tmp
        self.home = tmp / "home"
        self.deploy = self.home / ".steadfaste-fleet"
        self.gitconfig = tmp / "gitconfig"
        self.scan_root = tmp / "scan"
        self.stubs = tmp / "stubs"
        self.sysbin = tmp / "sysbin"
        self.calls = tmp / "stub-calls.log"
        self.crontab_file = tmp / "crontab.txt"
        self._template_factory = template_factory
        self.context_cli = tmp / "fleet-context-stub.py"
        self.inc = tmp / "inc"
        if create:
            self._create()
        self.env = {
            "PATH": f"{self.stubs}:{self.sysbin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.home),
            "USER": os.environ.get("USER", "test"),
            "LOGNAME": os.environ.get("LOGNAME", "test"),
            "TMPDIR": str(tmp),
            "LANG": "en_US.UTF-8",
            "FLEET_TEST": "1",
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FLEET_SCAN_ROOTS": str(self.scan_root),
            "FLEET_DEPLOY_HOME": str(self.deploy),
            "MCP_CLI_FALLBACK_DIRS": "",
            "FLEET_STUB_LOG": str(self.calls),
            "FLEET_STUB_CRONTAB": str(self.crontab_file),
            "AGENT_NAME": "testagent",
            "FLEET_CONTEXT_CLI": str(self.context_cli),
        }
        for keep in ("PRE_COMMIT_SCORE_DB", "TELEGRAM_NOTIFY_ENV_FILE"):
            if keep in os.environ:
                self.env[keep] = os.environ[keep]
        self.assert_contained()

    def _create(self):
        tmp = self.tmp
        for d in (self.home, self.scan_root, self.stubs, self.sysbin):
            d.mkdir(parents=True)
        self.gitconfig.write_text("[user]\n\tname = t\n\temail = t@example.com\n"
                                  "[init]\n\tdefaultBranch = main\n")
        # The tools the scripts need, and nothing harness-shaped.
        # python3 is a wrapper, not a symlink: a symlinked venv interpreter loses its
        # venv (pyvenv.cfg is looked up beside the link), and the fleet tools need yaml.
        _write_exec(self.sysbin / "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (self.sysbin / "git").symlink_to(shutil.which("git", path="/usr/bin:/bin")
                                         or shutil.which("git"))
        for name in STUB_ALWAYS:
            self.stub(name, rc=1 if name == "sudo" else 0)
        # The fleet-context CLI `fleet harness verify` calls: a stub, so no test reaches
        # a real memory store.
        _write_exec(self.context_cli, '#!/usr/bin/env python3\nprint(\'{"card": {}}\')\n')
        # Copies of the sourced helpers OUTSIDE any clone, so the script-relative
        # walk-up cannot land on this worktree.
        self.inc.mkdir()
        for n in ("paths.inc.sh", "prereqs.inc.sh", "repo-scan.inc.sh", "mcp-surface.inc.sh"):
            shutil.copy2(INSTALL / n, self.inc / n)

    # ── safety ──────────────────────────────────────────────
    def _under_tmp(self, p: str | Path) -> bool:
        rp = Path(os.path.realpath(p))
        return rp == Path(os.path.realpath(self.tmp)) or Path(os.path.realpath(self.tmp)) in rp.parents

    def assert_contained(self):
        for key in ("HOME", "GIT_CONFIG_GLOBAL", "FLEET_DEPLOY_HOME"):
            assert self._under_tmp(self.env[key]), f"{key} escapes tmp_path: {self.env[key]}"
        for root in self.env["FLEET_SCAN_ROOTS"].split(":"):
            assert self._under_tmp(root), f"scan root escapes tmp_path: {root}"
        assert self.env["PATH"].split(":")[0] == str(self.stubs)
        for name in STUB_ALWAYS:
            assert (self.stubs / name).is_file(), f"{name} must be stubbed"
        assert self.env["FLEET_TEST"] == "1"

    # ── stubs ───────────────────────────────────────────────
    def stub(self, name: str, body: str = "", rc: int = 0) -> Path:
        """A stub CLI on PATH: logs its call, runs `body` (bash), exits rc."""
        if not body:
            body = self.STUB_BODIES.get(name, "")
        if name == "crontab" and not body:
            body = ('if [ "${1:-}" = "-l" ]; then [ -f "$FLEET_STUB_CRONTAB" ] && '
                    'cat "$FLEET_STUB_CRONTAB"; exit 0; fi\n'
                    'if [ "${1:-}" = "-" ]; then cat > "$FLEET_STUB_CRONTAB.new"; '
                    'mv "$FLEET_STUB_CRONTAB.new" "$FLEET_STUB_CRONTAB"; exit 0; fi\n')
        script = ("#!/bin/bash\n"
                  f'echo "{name} $*" >> "$FLEET_STUB_LOG"\n'
                  f"{body}\nexit {rc}\n")
        return _write_exec(self.stubs / name, script)

    def calls_of(self, name: str) -> list[str]:
        if not self.calls.exists():
            return []
        return [l for l in self.calls.read_text().splitlines() if l.split(" ", 1)[0] == name]

    # ── runs ────────────────────────────────────────────────
    def run(self, argv, *, extra_env=None, unset=(), stdin=subprocess.DEVNULL, cwd=None,
            timeout=180):
        env = dict(self.env)
        env.update(extra_env or {})
        for k in unset:
            env.pop(k, None)
        for key in ("HOME", "GIT_CONFIG_GLOBAL", "FLEET_DEPLOY_HOME"):
            assert self._under_tmp(env[key]), f"{key} escapes tmp_path"
        return subprocess.run([str(a) for a in argv], env=env, capture_output=True, text=True,
                              stdin=stdin, cwd=str(cwd or self.tmp), timeout=timeout)

    def bash(self, script: str, *, interp: str = "bash", **kw):
        """Run a bash snippet with $INSTALL = the tmp copy of the helpers."""
        return self.run([interp, "-c", script], extra_env={"INSTALL": str(self.inc),
                                                           **(kw.pop("extra_env", None) or {})},
                        **kw)

    def git(self, *args, cwd=None, check=True):
        r = self.run(["git", *args], cwd=cwd)
        if check:
            assert r.returncode == 0, r.stderr
        return r

    # ── fixture repos ───────────────────────────────────────
    def make_clone(self, path: Path, *, full: bool = False) -> Path:
        """A steadfaste-fleet source root at `path` (marker files + git), or a full
        clone of the working-tree template when full=True."""
        path = Path(path)
        if full:
            path.parent.mkdir(parents=True, exist_ok=True)
            template = Path(self._template_factory())
            # A clone of this repo takes 1 to 3 s, a copy of one 0.15 s, and the result is the same
            # (origin included). So it is cloned once, beside the template, and copied from there.
            first = template.parent / "pristine-clone"
            if not first.exists():
                half = first.with_name("clone-in-progress")      # a clone that died is never the one reused
                shutil.rmtree(half, ignore_errors=True)
                self.git("clone", "-q", "--no-local", str(template), str(half))
                half.rename(first)
            if path.exists():               # `cp -a src dst` would nest inside an existing dst
                self.git("clone", "-q", "--no-local", str(template), str(path))
            else:
                _copy_tree(first, path)
            return path
        (path / "ops" / "scripts").mkdir(parents=True, exist_ok=True)
        (path / "AGENTS.md").write_text("# fixture\n")
        (path / "ops" / "scripts" / "fleet-update.sh").write_text("#!/bin/bash\n")
        self.git("init", "-q", str(path))
        self.git("add", "-A", cwd=path)
        self.git("commit", "-q", "-m", "fixture", cwd=path)
        return path

    # ── stub deploy / doctor (a real deploy reaches system paths: never run) ──
    STUB_DEPLOY = r'''#!/bin/bash
# fixture stub of fleet-update.sh: logs, writes a minimal deploy dir, never deploys.
echo "fleet-update-stub $*" >> "$FLEET_STUB_LOG"
D="${FLEET_DEPLOY_HOME:?}"
mkdir -p "$D/scripts" "$D/state"
printf 'steadfaste-fleet deploy dir (stub)\n' > "$D/.steadfaste-deploy"
printf '#!/bin/bash\necho deployed-fleet-update "$@"\n' > "$D/scripts/fleet-update.sh"
cat > "$D/scripts/fleet-doctor.py" <<'PY'
import os, sys
with open(os.environ["FLEET_STUB_LOG"], "a") as f:
    f.write("doctor " + " ".join(sys.argv[1:]) + "\n")
print("stub doctor")
sys.exit(int(os.environ.get("FLEET_STUB_DOCTOR_RC", "0")))
PY
if [ "${FLEET_TEST_FAIL_AT:-}" = "fleet-update-late" ]; then
  echo "FLEET_TEST_FAIL_AT=fleet-update-late: simulated failure" >&2; exit 1
fi
exit 0
'''

    def stub_deploy(self, clone: Path, *, commit: bool = True) -> Path:
        """Replace the clone's fleet-update.sh with the fixture stub (committed, so the
        tree stays clean)."""
        fu = Path(clone) / "ops" / "scripts" / "fleet-update.sh"
        _write_exec(fu, self.STUB_DEPLOY)
        if commit:
            self.git("-C", str(clone), "add", "-A")
            self.git("-C", str(clone), "commit", "-q", "-m", "fixture: stub deploy")
        return fu

    def stub_doctor(self) -> Path:
        """A deployed doctor stub — `fleet doctor` runs the deployed copy first, so the
        real doctor never runs inside the fixture."""
        d = self.deploy / "scripts"
        d.mkdir(parents=True, exist_ok=True)
        return _write_exec(d / "fleet-doctor.py",
                           "import os, sys\n"
                           "open(os.environ['FLEET_STUB_LOG'], 'a').write("
                           "'doctor ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                           "print('stub doctor')\n"
                           "sys.exit(int(os.environ.get('FLEET_STUB_DOCTOR_RC', '0')))\n")

    def snapshot(self, root: Path | None = None) -> dict:
        """path -> (mode, content bytes) for every file/link under root (HOME)."""
        root = Path(root or self.home)
        out = {}
        for dirpath, dirnames, filenames in os.walk(root):
            for n in dirnames + filenames:
                p = Path(dirpath) / n
                rel = str(p.relative_to(root))
                if p.is_symlink():
                    out[rel] = ("link", os.readlink(p))
                elif p.is_file():
                    out[rel] = ("file", p.read_bytes())
                else:
                    out[rel] = ("dir", None)
        return out


@pytest.fixture
def fleet_env(tmp_path, request):
    def template():
        return request.getfixturevalue("source_template")
    env = FleetEnv(tmp_path, template)
    yield env
    env.assert_contained()


# ── a prepared env, built once and restored for each test ──────────────────────
# Building one (a full clone + `fleet install`) took about 10 s of a 12 s uninstall test,
# and 33 cases built one of the same three. A restored copy stands at the SAME path as the env
# that was built, because an install records absolute paths (the global hooksPath, the
# launchd plist, state/source-dir).

def _copy_tree(src: Path, dst: Path) -> None:
    """A faithful copy (modes, times, links). On APFS one clonefile(2) call copies the whole
    tree without copying a byte: 0.1 s, where `cp -a` took 3 s. Elsewhere, or if the clone is
    refused (another volume), a plain archive copy."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        libc.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        if libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
            return
        if dst.exists():
            raise OSError(f"clonefile left a partial copy at {dst}")
    subprocess.run(["cp", "-a", str(src), str(dst)], check=True, capture_output=True)


class PreparedEnvs:
    def __init__(self, base: Path, template_factory):
        self.base = base
        self._template_factory = template_factory
        self._built: dict[str, object] = {}
        self._n = 0

    def get(self, key: str, build):
        """(env, what `build(env)` returned). `build` runs once per key; every call —
        the first too — gets a fresh copy of the tree it left, so nothing a test did
        to its env reaches the next one."""
        work = self.base / key / "t"
        pristine = self.base / key / "pristine"
        if key not in self._built:
            try:
                self._built[key] = build(FleetEnv(work, self._template_factory))
            except BaseException:
                if work.exists():      # a failed build is rebuilt by the next test, not reused
                    self._discard(work)
                raise
            work.rename(pristine)
        elif work.exists():
            self._discard(work)
        _copy_tree(pristine, work)
        return FleetEnv(work, self._template_factory, create=False), self._built[key]

    def cleanup(self) -> None:
        """Drop the pristine and discarded trees (most of a run's disk use). The last env of each
        key stays, for a failed run."""
        for tree in (*self.base.glob("discarded-*"), *self.base.glob("*/pristine")):
            shutil.rmtree(tree, ignore_errors=True)

    def _discard(self, tree: Path) -> None:
        # Moved aside, not deleted: like every tmp_path it sits under pytest's base temp
        # directory. Deleting 40 trees between the tests cost a minute; _prepared_envs deletes them once, at the end.
        self._n += 1
        tree.rename(self.base / f"discarded-{self._n}")


@pytest.fixture(scope="session")
def _prepared_envs(tmp_path_factory, request):
    envs = PreparedEnvs(tmp_path_factory.mktemp("prepared-envs"),
                        lambda: request.getfixturevalue("source_template"))
    yield envs
    envs.cleanup()


@pytest.fixture
def prepared_env(_prepared_envs):
    """prepared_env(key, build) -> (FleetEnv, build's result): the env `build` prepared,
    restored from a copy. Use it when a test's FIRST step is the same expensive setup as
    other tests'; a test that prepares the host BEFORE that step builds its own."""
    handed = []

    def get(key: str, build):
        env, built = _prepared_envs.get(key, build)
        handed.append(env)
        return env, built
    yield get
    for env in handed:
        env.assert_contained()
