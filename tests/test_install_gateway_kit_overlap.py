#!/usr/bin/env python3
"""install-gateway-agent.sh refuses (install, --check) or warns about (--restart-loaded)
a fleet bot token that a telegram-agents kit home also uses — slice 1a, P0.3.

Every fixture drives the REAL shell script under macOS /bin/bash (3.2) with:
  HOME=<tmp>/home            the fleet env is the planted <tmp>/home/steadfaste-fleet/.env
  FLEET_DEPLOY_HOME=<tmp>/deploy, HERMES_ENV_FILE=<tmp>/hermes.env
  --user-home <tmp>/uh       the kit side (never the real uid home)
  a stub launchctl FIRST on PATH, keeping "loaded" state as files and logging calls;
  each run aborts unless `command -v launchctl` IS that stub.
Copied-stub fixtures run a COPY of the script beside a stub tga_homes.py that writes a
marker file, so the test proves the stub is what actually ran; the real helper in
ops/telegram-agents/ is never modified.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="install-gateway-agent.sh is launchd-only: macOS fixtures")

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "ops" / "scripts" / "install" / "install-gateway-agent.sh"
HELPER = REPO / "ops" / "telegram-agents" / "tga_homes.py"
UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"
BASH = "/bin/bash"

TOKEN = "123456:fleet-claude-throwaway-token"
OTHER = "654321:fleet-codex-throwaway-token"
KIT_KEY = "TGA_CLAUDE_0123456789AB_BOT_TOKEN"
L = "com.hermes.fleet-gateway-claude"
TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.hermes.fleet-gateway</string>
<key>ProgramArguments</key><array><string>/usr/bin/true</string><string>/x/.steadfaste-fleet/gateway.yaml</string></array>
<key>StandardOutPath</key><string>/x/Library/Logs/com.hermes.fleet-gateway.log</string>
</dict></plist>
"""
# Tools the script (and the stub launchctl) need, for the restricted-PATH fixtures.
TOOLS = ("basename", "dirname", "id", "sleep", "mktemp", "rm", "grep", "cat", "touch",
         "sed", "plutil", "mv", "mkdir")

needs_non_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root ignores chmod 000, so an unreadable path cannot be made")


def _refused_c6(rc):
    return f"refused: cannot verify kit-token overlap (helper failed: rc {rc})\nnothing installed\n"


def _warn_c6(rc):
    return f"warning: cannot verify kit-token overlap (helper failed: rc {rc}); token overlap not checked\n"


def _restarted(*agents):
    return "".join(f"  ✓ restarted com.hermes.fleet-gateway-{a}\n" for a in agents)


class Host:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.uh = tmp_path / "uh"
        self.deploy = tmp_path / "deploy"
        self.bin = tmp_path / "bin"
        self.state = tmp_path / "loaded"
        self.log = tmp_path / "launchctl.log"
        self.agents = self.home / "Library" / "LaunchAgents"
        for d in (self.home, self.uh, self.deploy / "templates", self.bin, self.state):
            d.mkdir(parents=True)
        (self.deploy / "templates" / "com.hermes.fleet-gateway.plist").write_text(TEMPLATE)
        (tmp_path / "hermes.env").write_text("TELEGRAM_BOT_TOKEN=999:hermes-throwaway\n")
        stub = self.bin / "launchctl"
        stub.write_text(f"""#!/bin/bash
echo "$*" >> '{self.log}'
case "$1" in
  list)      [[ -f '{self.state}'/"$2" ]] ;;
  bootout)   rm -f '{self.state}'/"${{2##*/}}" ;;
  bootstrap) label="$(basename "$3" .plist)"; touch '{self.state}'/"$label" ;;
esac
""")
        stub.chmod(0o755)
        self._restore = []
        self.fleet_env(f"TELEGRAM_BOT_TOKEN_CLAUDE={TOKEN}\nTELEGRAM_BOT_TOKEN_CODEX={OTHER}\n")

    # -- fleet side
    def fleet_env(self, text, newline="\n"):
        p = self.home / "steadfaste-fleet" / ".env"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.replace("\n", newline).encode())
        return p

    def job(self, agent="claude", ref=None, loaded=False):
        ref = ref or f"TELEGRAM_BOT_TOKEN_{agent.upper()}"
        (self.deploy / f"gateway-{agent}.yaml").write_text(
            '{"bots": [{"token_ref": "%s"}], "state_namespace": "%s"}' % (ref, agent))
        if loaded:
            self.agents.mkdir(parents=True, exist_ok=True)
            (self.agents / f"com.hermes.fleet-gateway-{agent}.plist").write_text(TEMPLATE)
            (self.state / f"com.hermes.fleet-gateway-{agent}").touch()

    # -- kit side
    def kit(self, rel=".telegram-agents", text=f"{KIT_KEY}={TOKEN}\n", newline="\n"):
        d = self.uh / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "env").write_bytes(text.replace("\n", newline).encode())
        return d

    def registry(self, text):
        p = self.uh / ".config" / "telegram-agents" / "homes"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def chmod0(self, path):
        self._restore.append((path, stat.S_IMODE(os.lstat(path).st_mode)))
        os.chmod(path, 0)

    def restore(self):
        for p, mode in reversed(self._restore):
            os.chmod(p, mode)

    # -- running
    def env(self, path_dirs=None, **extra):
        path = f"{self.bin}:{os.environ['PATH']}" if path_dirs is None else path_dirs
        e = {"PATH": path, "HOME": str(self.home), "FLEET_DEPLOY_HOME": str(self.deploy),
             "HERMES_ENV_FILE": str(self.tmp / "hermes.env"), "GATEWAY_LOAD_RETRY_S": "0",
             "TMPDIR": str(self.tmp), "LANG": "en_US.UTF-8"}
        e.update(extra)
        return e

    def run(self, *args, script=INSTALLER, env=None, timeout=60):
        env = env or self.env()
        which = subprocess.run([BASH, "-c", "command -v launchctl"], env=env,
                               capture_output=True, text=True).stdout.strip()
        if which != str(self.bin / "launchctl"):
            pytest.fail(f"ABORT: launchctl resolves to {which!r}, not the stub — refusing to run")
        return subprocess.run([BASH, str(script), *args, "--user-home", str(self.uh)],
                              env=env, capture_output=True, text=True, timeout=timeout)

    def install(self, *extra, **kw):
        return self.run("claude", *extra, **kw)

    def restart(self, **kw):
        return self.run("--restart-loaded", **kw)

    @property
    def plist(self):
        return self.agents / f"{L}.plist"

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def restricted_path(self, with_python):
        d = self.tmp / "rbin"
        d.mkdir(exist_ok=True)
        for t in TOOLS:
            src = shutil.which(t)
            assert src, f"{t} not found on this host"
            (d / t).symlink_to(src)
        (d / "launchctl").symlink_to(self.bin / "launchctl")
        if with_python:
            (d / "python3").symlink_to(os.path.realpath(shutil.which("python3")))
        # launchctl must still be found first and be the stub: rbin/launchctl -> stub
        return f"{self.bin}:{d}"

    def copy_tree(self, rel, stub=None, real_helper=False, at=None, decoy=None, git=False):
        """Copy the installer to <tmp>/<rel>/install-gateway-agent.sh. stub/decoy are
        (stdout, rc) for a stub tga_homes.py beside it / at `at` (relative to tmp)."""
        sd = self.tmp / rel
        sd.mkdir(parents=True)
        script = sd / "install-gateway-agent.sh"
        shutil.copy(INSTALLER, script)
        markers = {}
        if real_helper:
            shutil.copy(HELPER, sd / "tga_homes.py")
        if stub is not None:
            markers["stub"] = self._stub(sd / "tga_homes.py", *stub)
        if decoy is not None:
            markers["decoy"] = self._stub(self.tmp / at, *decoy)
        if git:
            (self.tmp / git).mkdir(parents=True)
        return script, markers

    def _stub(self, path, out, rc):
        path.parent.mkdir(parents=True, exist_ok=True)
        marker = self.tmp / f"marker-{len(list(self.tmp.glob('marker-*')))}-{path.parent.name}"
        path.write_text(
            "import sys\n"
            f"open({str(marker)!r}, 'a').write('ran\\n')\n"
            "sys.stdin.read()\n"
            f"sys.stdout.write({out!r})\n"
            f"sys.exit({rc})\n")
        return marker


def ran(marker):
    return marker.read_text().count("ran\n") if marker.exists() else 0


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.restore()


def test_runs_under_macos_bash_3_2():
    out = subprocess.run([BASH, "--version"], capture_output=True, text=True).stdout
    assert out.startswith("GNU bash, version 3.2"), out.splitlines()[0]


# ── the kit-side rows, on BOTH paths ──────────────────────────────────────

def _row_match(h):
    h.kit()
    return ["MATCH ~/.telegram-agents"]


def _row_c1(h):
    h.chmod0(h.kit() / "env")
    return ["CANNOT ~/.telegram-agents/env unreadable"]


def _row_c2(h):
    h.chmod0(h.registry(f"{h.uh}/kitB\n"))
    return ["CANNOT ~/.config/telegram-agents/homes unreadable"]


def _row_c3(h):
    h.registry("relative/kit\n")
    return ["CANNOT ~/.config/telegram-agents/homes line 1: not an absolute or ~/ path"]


def _row_c4(h):
    h.chmod0(h.kit())
    return ["CANNOT ~/.telegram-agents not searchable"]


def _row_c7(h):
    d = h.uh / ".telegram-agents"
    d.mkdir()
    os.mkfifo(d / "env")
    return ["CANNOT ~/.telegram-agents/env not a regular file"]


def _row_combined(h):
    h.kit()                                   # home A (default) matches
    h.chmod0(h.kit("kitB", f"{KIT_KEY}=x\n") / "env")   # home B unreadable
    h.registry(f"{h.uh}/kitB\n")
    return ["MATCH ~/.telegram-agents", "CANNOT ~/kitB/env unreadable"]


ROWS = {"MATCH": _row_match, "C1": _row_c1, "C2": _row_c2, "C3": _row_c3,
        "C4": _row_c4, "C7": _row_c7, "combined": _row_combined}
CHMOD_ROWS = {"C1", "C2", "C4", "combined"}


def _refused(lines, label=L):
    out = []
    for ln in lines:
        if ln.startswith("MATCH "):
            out.append(f"refused: {label} uses a token also used by kit home {ln[6:]}")
        else:
            path, reason = _split_cannot(ln)
            out.append(f"refused: cannot verify against {path} ({reason})")
    return "".join(x + "\n" for x in out) + "nothing installed\n"


def _warned(lines, label=L):
    out = []
    for ln in lines:
        if ln.startswith("MATCH "):
            out.append(f"warning: {label} uses a token also used by kit home {ln[6:]}; "
                       "it will crash-loop until one of them changes token")
        else:
            path, reason = _split_cannot(ln)
            out.append(f"warning: cannot verify against {path} ({reason}); token overlap not checked")
    return "".join(x + "\n" for x in out)


def _split_cannot(ln):
    m = re.match(r"^CANNOT (.+) (unreadable|not searchable|not a regular file|timed out|"
                 r"line \d+: not an absolute or ~/ path)$", ln)
    return m.group(1), m.group(2)


@pytest.mark.parametrize("row", list(ROWS))
@pytest.mark.parametrize("mode", ["install", "--check"])
def test_install_path_refuses_each_row(host, row, mode):
    if row in CHMOD_ROWS and os.geteuid() == 0:
        pytest.skip("root ignores chmod 000, so an unreadable path cannot be made")
    host.job()
    lines = ROWS[row](host)
    r = host.install(*([] if mode == "install" else ["--check"]))
    assert r.returncode == 1, r.stderr
    assert r.stdout == _refused(lines)
    assert not host.plist.exists() and "bootstrap" not in host.calls()
    assert f"TEST MODE: kit-token check uses {host.uh}" in r.stderr
    assert TOKEN not in r.stdout + r.stderr


@pytest.mark.parametrize("row", list(ROWS))
def test_restart_path_warns_for_each_row(host, row):
    if row in CHMOD_ROWS and os.geteuid() == 0:
        pytest.skip("root ignores chmod 000, so an unreadable path cannot be made")
    host.job(loaded=True)
    lines = ROWS[row](host)
    r = host.restart()
    assert r.returncode == 0, r.stderr
    assert r.stdout == _restarted("claude") + _warned(lines)
    assert f"bootstrap gui/{os.getuid()} {host.plist}" in host.calls()
    assert TOKEN not in r.stdout + r.stderr


def test_inert_installs(host):
    host.job()
    r = host.install()
    assert r.returncode == 0, r.stderr
    assert host.plist.exists() and f"✓ loaded {L}" in r.stdout
    assert "refused" not in r.stdout and "nothing installed" not in r.stdout
    assert f"TEST MODE: kit-token check uses {host.uh}" in r.stderr


def test_inert_check_changes_nothing(host):
    host.job()
    r = host.install("--check")
    assert r.returncode == 0, r.stderr
    assert not host.plist.exists() and host.calls() == ""


def test_inert_restart_prints_no_warning(host):
    host.job(loaded=True)
    r = host.restart()
    assert r.returncode == 0 and r.stdout == _restarted("claude")
    assert f"TEST MODE: kit-token check uses {host.uh}" in r.stderr


# ── normalisation: the same token written differently on each side → MATCH ───

NORMALISE = {
    "quoted-fleet-unquoted-kit": (f'TELEGRAM_BOT_TOKEN_CLAUDE="{TOKEN}"\n', f"{KIT_KEY}={TOKEN}\n", "\n"),
    "export-form": (f"export TELEGRAM_BOT_TOKEN_CLAUDE={TOKEN}\n", f"export {KIT_KEY}={TOKEN}\n", "\n"),
    "crlf": (f"TELEGRAM_BOT_TOKEN_CLAUDE={TOKEN}\n", f"{KIT_KEY}={TOKEN}\n", "\r\n"),
}


@pytest.mark.parametrize("case", list(NORMALISE))
def test_normalised_tokens_match_on_install(host, case):
    fleet, kit, nl = NORMALISE[case]
    host.fleet_env(fleet, nl)
    host.kit(text=kit, newline=nl)
    host.job()
    r = host.install()
    assert r.returncode == 1 and r.stdout == _refused(["MATCH ~/.telegram-agents"])
    assert not host.plist.exists()


@pytest.mark.parametrize("case", list(NORMALISE))
def test_normalised_tokens_match_on_restart(host, case):
    fleet, kit, nl = NORMALISE[case]
    host.fleet_env(fleet, nl)
    host.kit(text=kit, newline=nl)
    host.job(loaded=True)
    r = host.restart()
    assert r.returncode == 0
    assert r.stdout == _restarted("claude") + _warned(["MATCH ~/.telegram-agents"])


# ── C6 and C8 via copied-tree stub helpers ───────────────────────────────

C6_STUBS = {
    "exit-7": ("", 7),
    "decoy-match-exit-7": ("MATCH ~/.telegram-agents\n", 7),
    "rc0-with-stdout": ("CANNOT ~/x unreadable\n", 0),
    "rc10-no-lines": ("", 10),
    "rc11-no-lines": ("", 11),
    "rc10-without-match": ("CANNOT ~/x unreadable\n", 10),
    "rc11-with-match": ("MATCH ~/.telegram-agents\n", 11),
    "rc10-unparseable": ("MATCH ~/.telegram-agents\nnot a helper line\n", 10),
    "rc11-unparseable": ("CANNOT ~/x some other reason\n", 11),
}


@pytest.mark.parametrize("case", list(C6_STUBS))
def test_c6_install_prints_only_the_c6_line(host, case):
    out, rc = C6_STUBS[case]
    script, m = host.copy_tree("tree/scripts", stub=(out, rc))
    host.job()
    r = host.install(script=script)
    assert ran(m["stub"]) == 1
    assert r.returncode == 1 and r.stdout == _refused_c6(rc)
    assert not host.plist.exists() and "bootstrap" not in host.calls()


@pytest.mark.parametrize("case", list(C6_STUBS))
def test_c6_restart_prints_only_the_c6_warning(host, case):
    out, rc = C6_STUBS[case]
    script, m = host.copy_tree("tree/scripts", stub=(out, rc))
    host.job(loaded=True)
    r = host.restart(script=script)
    assert ran(m["stub"]) == 1
    assert r.returncode == 0 and r.stdout == _restarted("claude") + _warn_c6(rc)
    assert "bootstrap" in host.calls()


C8 = ("CANNOT ~/.telegram-agents/env timed out\n", 11)


def test_c8_timed_out_install(host):
    script, m = host.copy_tree("tree/scripts", stub=C8)
    host.job()
    r = host.install(script=script)
    assert ran(m["stub"]) == 1
    assert r.returncode == 1
    assert r.stdout == "refused: cannot verify against ~/.telegram-agents/env (timed out)\nnothing installed\n"
    assert not host.plist.exists()


def test_c8_timed_out_restart(host):
    script, m = host.copy_tree("tree/scripts", stub=C8)
    host.job(loaded=True)
    r = host.restart(script=script)
    assert ran(m["stub"]) == 1
    assert r.returncode == 0 and r.stdout == _restarted("claude") + (
        "warning: cannot verify against ~/.telegram-agents/env (timed out); token overlap not checked\n")


# ── layout switch: which tga_homes.py, never the other ───────────────────

CLEAN = ("", 0)
DECOY = ("", 7)


def test_repo_layout_ignores_a_stray_helper_beside_the_script(host):
    script, m = host.copy_tree("r/ops/scripts/install", stub=DECOY,
                               at="r/ops/telegram-agents/tga_homes.py", decoy=CLEAN, git="r/.git")
    # here "stub" is the stray one beside the script, "decoy" the repo-layout helper
    host.job()
    r = host.install(script=script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ran(m["decoy"]) == 1 and ran(m["stub"]) == 0


@pytest.mark.parametrize("rel,git", [
    ("x/ops/scripts/install", None),           # ops-rooted deploy-shaped copy, no .git
    ("y/devops/scripts/install", None),         # devops: last components are not ops/...
    ("z/devops/scripts/install", "z/.git"),     # devops even WITH a .git above it
])
def test_deployed_layout_never_uses_the_repo_helper(host, rel, git):
    root = Path(rel).parts[0] + "/" + Path(rel).parts[1]
    script, m = host.copy_tree(rel, stub=CLEAN, at=f"{root}/telegram-agents/tga_homes.py",
                               decoy=DECOY, git=git or False)
    host.job()
    r = host.install(script=script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ran(m["stub"]) == 1 and ran(m["decoy"]) == 0


def test_repo_layout_missing_helper_is_c6_without_fallback(host):
    script, m = host.copy_tree("r/ops/scripts/install", stub=CLEAN, git="r/.git")
    host.job()
    r = host.install(script=script)
    assert ran(m["stub"]) == 0
    assert r.returncode == 1 and r.stdout == _refused_c6(2)
    assert not host.plist.exists()


def test_deployed_layout_missing_helper_is_c6_without_fallback(host):
    script, m = host.copy_tree("x/ops/scripts/install", at="x/ops/telegram-agents/tga_homes.py",
                               decoy=CLEAN)
    host.job()
    r = host.install(script=script)
    assert ran(m["decoy"]) == 0
    assert r.returncode == 1 and r.stdout == _refused_c6(2)


def test_deployed_layout_with_the_real_helper_inert_installs(host):
    script, _ = host.copy_tree("deployed/scripts", real_helper=True)
    host.job()
    r = host.install(script=script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.plist.exists()


def test_deployed_layout_with_the_real_helper_matches(host):
    script, _ = host.copy_tree("deployed/scripts", real_helper=True)
    host.job()
    host.kit()
    r = host.install(script=script)
    assert r.returncode == 1 and r.stdout == _refused(["MATCH ~/.telegram-agents"])


# ── --restart-loaded: ordering, iteration, token sources ─────────────────

def test_two_jobs_restart_lines_come_before_exactly_one_warning(host):
    host.job("claude", loaded=True)
    host.job("codex", loaded=True)
    host.kit()                                   # matches claude's token only
    r = host.restart()
    assert r.returncode == 0, r.stderr
    assert r.stdout == _restarted("claude", "codex") + _warned(["MATCH ~/.telegram-agents"])


def test_every_loaded_job_is_checked_once_and_unloaded_ones_not(host):
    host.fleet_env("".join(f"TELEGRAM_BOT_TOKEN_{a.upper()}=tok-{a}\n" for a in ("a1", "a2", "a3", "a4")))
    for a in ("a1", "a2", "a3"):
        host.job(a, loaded=True)
    host.job("a4", loaded=True)
    (host.state / "com.hermes.fleet-gateway-a4").unlink()     # installed, not loaded
    script, m = host.copy_tree("tree/scripts", stub=CLEAN)
    r = host.restart(script=script)
    assert r.returncode == 0
    assert r.stdout.count("✓ restarted") == 3 and "a4 is not loaded" in r.stdout
    assert ran(m["stub"]) == 3


def test_restart_reads_the_planted_home_fleet_env(host):
    host.job(loaded=True)
    host.kit()
    r = host.restart()             # no FLEET_ENV_FILE: $HOME/steadfaste-fleet/.env
    assert r.stdout == _restarted("claude") + _warned(["MATCH ~/.telegram-agents"])


def test_restart_honours_fleet_env_file(host):
    host.fleet_env("TELEGRAM_BOT_TOKEN_CLAUDE=not-the-kit-token\n")
    other = host.tmp / "other.env"
    other.write_text(f"TELEGRAM_BOT_TOKEN_CLAUDE={TOKEN}\n")
    host.job(loaded=True)
    host.kit()
    r = host.restart(env=host.env(FLEET_ENV_FILE=str(other)))
    assert r.stdout == _restarted("claude") + _warned(["MATCH ~/.telegram-agents"])
    r2 = host.restart()
    assert r2.stdout == _restarted("claude")


def test_restart_unset_token_or_unreadable_config_warns_and_restarts(host):
    host.job("claude", ref="TELEGRAM_UNSET", loaded=True)
    host.job("codex", loaded=True)
    (host.deploy / "gateway-codex.yaml").write_text("not json")
    r = host.restart()
    assert r.returncode == 0
    assert r.stdout == _restarted("claude", "codex") + (
        f"warning: cannot read {L}'s token; token overlap not checked\n"
        "warning: cannot read com.hermes.fleet-gateway-codex's token; token overlap not checked\n")


def test_restart_without_python3_warns_and_restarts(host):
    host.job(loaded=True)
    host.kit()
    env = host.env(path_dirs=host.restricted_path(with_python=False))
    assert subprocess.run([BASH, "-c", "command -v python3"], env=env).returncode != 0
    r = host.restart(env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == _restarted("claude") + f"warning: cannot read {L}'s token; token overlap not checked\n"


def test_inert_install_needs_no_timeout_gtimeout_or_perl(host):
    host.job()
    env = host.env(path_dirs=host.restricted_path(with_python=True))
    for tool in ("timeout", "gtimeout", "perl"):
        assert subprocess.run([BASH, "-c", f"command -v {tool}"], env=env).returncode != 0, tool
    r = host.install(env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.plist.exists()


# ── a FIFO fleet env: bounded by read_job_token's own 10 s alarm ─────────

def test_fifo_fleet_env_install_refuses_within_the_alarm(host):
    fifo = host.tmp / "fleet.fifo"
    os.mkfifo(fifo)
    host.job()
    r = host.install(env=host.env(FLEET_ENV_FILE=str(fifo)), timeout=40)
    assert r.returncode == 1 and r.stdout == ""
    err = [ln for ln in r.stderr.splitlines() if not ln.startswith("TEST MODE: ")]
    assert err == [f"✗ {fifo}: could not read the token within 10 s"]
    assert not host.plist.exists()


def test_fifo_fleet_env_restart_warns_and_restarts(host):
    fifo = host.tmp / "fleet.fifo"
    os.mkfifo(fifo)
    host.job(loaded=True)
    r = host.restart(env=host.env(FLEET_ENV_FILE=str(fifo)), timeout=40)
    assert r.returncode == 0
    assert r.stdout == _restarted("claude") + f"warning: cannot read {L}'s token; token overlap not checked\n"
    assert "bootstrap" in host.calls()


# ── source guards ────────────────────────────────────────────────────────

def test_check_block_names_no_home_path_and_fleet_update_never_passes_user_home():
    src = INSTALLER.read_text()
    assert src.count("# BEGIN tga-token-check") == 1 and src.count("# END tga-token-check") == 1
    block = src[src.index("# BEGIN tga-token-check"):src.index("# END tga-token-check")]
    assert "tga_user_home_arg" in block
    assert not re.search(r"\$\{?HOME\b", block)
    assert "~/" not in block
    upd = UPDATE.read_text()
    assert "--user-home" not in upd
    assert upd.count('register "ops/telegram-agents/tga_homes.py" "${FLEET_DEPLOY_HOME}/scripts/tga_homes.py"') == 1


def test_script_is_bash_3_2_clean():
    src = INSTALLER.read_text()
    for bad in ("declare -A", "mapfile", "readarray", ",,}", "^^}", "timeout ", "gtimeout", "perl"):
        assert bad not in src, bad
