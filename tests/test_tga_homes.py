#!/usr/bin/env python3
"""Tests for ops/telegram-agents/tga_homes.py -- the kit-home token check
(slice 1a P0.3) and the daemon's env_file lookup (P0.4 tests (a)-(h)).

Everything runs against tmpdirs passed as the user home; no real home is read.

Run: python3 -m pytest tests/test_tga_homes.py -q
"""
import importlib.util
import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_PATH = _REPO / "ops" / "telegram-agents" / "tga_homes.py"
_SPEC = importlib.util.spec_from_file_location("tga_homes", _PATH)
TH = importlib.util.module_from_spec(_SPEC)
sys.modules["tga_homes"] = TH
_SPEC.loader.exec_module(TH)

TOKEN = "123456:AAtokenvalue-xyz"
KEY = "TGA_PI_0123456789AB_BOT_TOKEN"


# --------------------------------------------------------------------------- helpers

@pytest.fixture
def uh(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def chmods():
    """Record chmod'ed paths and restore them so tmp cleanup works."""
    restore = []

    def do(path, mode):
        if os.geteuid() == 0:
            pytest.skip("running as root: chmod does not restrict root")
        path = Path(path)
        restore.append((path, path.stat().st_mode & 0o7777))
        os.chmod(path, mode)

    yield do
    for path, mode in reversed(restore):
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def write_env(home, text):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    (home / "env").write_text(text)
    return home / "env"


def write_registry(uh, lines):
    reg = Path(uh) / ".config" / "telegram-agents" / "homes"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("".join(line + "\n" for line in lines))
    return reg


def check(uh, token=TOKEN):
    return TH.check_token(token, str(uh))


def run_main(monkeypatch, capsys, argv, stdin=TOKEN + "\n", interval=10):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rc = TH.main(argv, interval=interval)
    out = capsys.readouterr()
    return rc, out.out.splitlines(), out.err


# --------------------------------------------------------------------------- parse_env / regex

def test_parse_env_rule_matches_installer():
    text = ('export A="x"\r\n'
            "B='y'\n"
            "  # comment=1\n"
            "\n"
            "noequals\n"
            "C = \"'z'\" \n"
            "D=a=b\n"
            "export # E=1\n")
    assert TH.parse_env(text) == {"A": "x", "B": "y", "C": "z", "D": "a=b"}


def test_parse_env_byte_for_byte_against_installer_rule(tmp_path):
    def env_values(path):  # copied from install-gateway-agent.sh:92-105
        vals = {}
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
        return vals
    text = ("export X=\"'q'\"\r\nY= 'a\"'\rZ=1 # not a comment\n#W=2\n"
            "export export V=3\n  K  =  v  \n")
    p = tmp_path / "e"
    p.write_bytes(text.encode())
    assert TH.parse_env(text) == env_values(p)


@pytest.mark.parametrize("key,ok", [
    ("TGA_PI_0123456789AB_BOT_TOKEN", True),
    ("TGA_CLAUDE_ABCDEF012345_BOT_TOKEN", True),
    ("TGA_PI_0123456789AB_FOO_BOT_TOKEN", False),
    ("TGA_PI_0123456789ab_BOT_TOKEN", False),
    ("TGA_FOO_0123456789AB_BOT_TOKEN", False),
    ("TELEGRAM_BOT_TOKEN", False),
])
def test_token_key_regex(key, ok):
    assert bool(TH.TOKEN_KEY_RE.match(key)) is ok


# --------------------------------------------------------------------------- home resolution

def test_paths(uh):
    assert TH.default_home(str(uh)) == str(uh) + "/.telegram-agents"
    assert TH.registry_path(str(uh)) == str(uh) + "/.config/telegram-agents/homes"


class _Pw:
    def __init__(self, d):
        self.pw_dir = d


def test_default_resolver_ignores_home_and_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", "/nonexistent-home")
    monkeypatch.setenv("XDG_STATE_HOME", "/nonexistent-xdg")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/nonexistent-xdg")
    monkeypatch.setattr(TH.pwd, "getpwuid", lambda uid: _Pw(str(tmp_path)))
    assert TH.default_user_home() == str(tmp_path)


def test_default_resolver_cli_uses_pwd(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", "/nonexistent-home")
    monkeypatch.setattr(TH.pwd, "getpwuid", lambda uid: _Pw(str(tmp_path)))
    write_env(tmp_path / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    rc, out, err = run_main(monkeypatch, capsys, ["check-token"])
    assert (rc, out, err) == (10, ["MATCH ~/.telegram-agents"], "")


def test_c5_home_lookup_failed(monkeypatch, capsys):
    def boom(uid):
        raise KeyError("getpwuid(): uid not found")
    monkeypatch.setattr(TH.pwd, "getpwuid", boom)
    with pytest.raises(TH.HomeLookupError):
        TH.default_user_home()
    rc, out, _ = run_main(monkeypatch, capsys, ["check-token"])
    assert (rc, out) == (11, ["CANNOT ~ home lookup failed"])


# --------------------------------------------------------------------------- check_token rows

def test_inert(uh):
    assert check(uh) == (0, [])


def test_match_default_home(uh):
    write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    assert check(uh) == (10, ["MATCH ~/.telegram-agents"])


def test_token_side_only_strip(uh):
    write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    assert check(uh, "  " + TOKEN + "\n")[0] == 10
    assert check(uh, '"' + TOKEN + '"')[0] == 0


@pytest.mark.parametrize("line", [
    '%s="%s"' % (KEY, TOKEN),
    "export %s=%s" % (KEY, TOKEN),
    "%s='%s'\r" % (KEY, TOKEN),
    "export %s=\"%s\"\r" % (KEY, TOKEN),
])
def test_normalisation(uh, line):
    write_env(uh / ".telegram-agents", "# kit\r\n" + line + "\n")
    assert check(uh) == (10, ["MATCH ~/.telegram-agents"])


def test_provider_key_equal_to_token_does_not_match(uh):
    write_env(uh / ".telegram-agents",
              "ANTHROPIC_API_KEY=%s\nTGA_PI_0123456789AB_FOO_BOT_TOKEN=%s\n" % (TOKEN, TOKEN))
    assert check(uh) == (0, [])


def test_home_without_env_holds_no_tokens(uh):
    (uh / ".telegram-agents").mkdir()
    assert check(uh) == (0, [])


def test_c1_unreadable_env(uh, chmods):
    env = write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    chmods(env, 0)
    assert check(uh) == (11, ["CANNOT ~/.telegram-agents/env unreadable"])


def test_c1_dangling_env_symlink(uh):
    (uh / ".telegram-agents").mkdir()
    os.symlink(str(uh / "gone"), str(uh / ".telegram-agents" / "env"))
    assert check(uh) == (11, ["CANNOT ~/.telegram-agents/env unreadable"])


def test_c1_dangling_registry_symlink(uh):
    d = uh / ".config" / "telegram-agents"
    d.mkdir(parents=True)
    os.symlink(str(uh / "gone"), str(d / "homes"))
    assert check(uh) == (11, ["CANNOT ~/.config/telegram-agents/homes unreadable"])


def test_c1_dangling_home_symlink(uh):
    os.symlink(str(uh / "gone"), str(uh / "kit"))
    write_registry(uh, ["~/kit"])
    assert check(uh) == (11, ["CANNOT ~/kit unreadable"])


def test_c2_unreadable_registry(uh, chmods):
    reg = write_registry(uh, ["~/kit"])
    chmods(reg, 0)
    assert check(uh) == (11, ["CANNOT ~/.config/telegram-agents/homes unreadable"])


def test_c3_malformed_line(uh):
    write_registry(uh, ["# c", "", "relative/kit", "~/ok"])
    assert check(uh) == (
        11, ["CANNOT ~/.config/telegram-agents/homes line 3: not an absolute or ~/ path"])


def test_registry_formats(uh, tmp_path):
    a = tmp_path / "abs-kit"
    write_env(a, "%s=%s\n" % (KEY, TOKEN))
    write_env(uh / "tilde-kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["# comment", "", "   ", str(a), "~/tilde-kit", "  # indented"])
    assert check(uh) == (10, ["MATCH %s" % a, "MATCH ~/tilde-kit"])


def test_absolute_line_under_home_is_abbreviated(uh):
    write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, [str(uh / "kit")])
    assert check(uh) == (10, ["MATCH ~/kit"])


def test_deleted_registered_home_is_absent(uh, tmp_path):
    write_registry(uh, [str(tmp_path / "deleted"), "~/also-gone"])
    assert check(uh) == (0, [])


def test_c4_home_unsearchable_single_line(uh, chmods):
    write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["~/kit"])
    chmods(uh, 0)
    assert check(uh) == (11, ["CANNOT ~ not searchable"])


def test_c4_parent_of_home_named(uh, chmods):
    write_env(uh / "p" / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["~/p/kit"])
    chmods(uh / "p", 0)
    assert check(uh) == (11, ["CANNOT ~/p not searchable"])


def test_c4_absolute_home_outside_user_home(uh, tmp_path, chmods):
    x = tmp_path / "x"
    write_env(x / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, [str(x / "kit")])
    chmods(x, 0)
    assert check(uh) == (11, ["CANNOT %s not searchable" % x])


def test_c4_symlink_into_unsearchable_dir_names_symlink(uh, tmp_path, chmods):
    x = tmp_path / "x"
    write_env(x / "kit", "%s=%s\n" % (KEY, TOKEN))
    os.symlink(str(x / "kit"), str(uh / "link"))
    write_registry(uh, ["~/link"])
    chmods(x, 0)
    assert check(uh) == (11, ["CANNOT ~/link not searchable"])


def test_c7_fifo_env_returns_promptly(uh):
    (uh / ".telegram-agents").mkdir()
    os.mkfifo(str(uh / ".telegram-agents" / "env"))
    t = time.monotonic()
    assert check(uh) == (11, ["CANNOT ~/.telegram-agents/env not a regular file"])
    assert time.monotonic() - t < 2


def test_c7_directory_registry(uh):
    (uh / ".config" / "telegram-agents" / "homes").mkdir(parents=True)
    assert check(uh) == (11, ["CANNOT ~/.config/telegram-agents/homes not a regular file"])


def test_c7_swap_between_stat_and_open(uh, monkeypatch):
    env = write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    real_open = os.open

    def swapping_open(path, flags, *a, **kw):
        if str(path) == str(env):
            os.unlink(path)
            os.mkfifo(path)
        return real_open(path, flags, *a, **kw)
    monkeypatch.setattr(TH.os, "open", swapping_open)
    assert check(uh) == (11, ["CANNOT ~/.telegram-agents/env not a regular file"])


def test_symlinked_env_to_regular_file_is_read(uh, tmp_path):
    real = tmp_path / "dotfiles-env"
    real.write_text("%s=%s\n" % (KEY, TOKEN))
    (uh / ".telegram-agents").mkdir()
    os.symlink(str(real), str(uh / ".telegram-agents" / "env"))
    assert check(uh) == (10, ["MATCH ~/.telegram-agents"])


def test_combined_match_then_unreadable(uh, chmods):
    write_env(uh / "a", "%s=%s\n" % (KEY, TOKEN))
    b_env = write_env(uh / "b", "%s=other\n" % KEY)
    write_registry(uh, ["~/a", "~/b"])
    chmods(b_env, 0)
    assert check(uh) == (10, ["MATCH ~/a", "CANNOT ~/b/env unreadable"])


def test_duplicate_lines_deduplicated(uh):
    write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["~/.telegram-agents", "~/.telegram-agents/", "bad", "bad"])
    rc, lines = check(uh)
    assert rc == 10
    assert lines == ["MATCH ~/.telegram-agents",
                     "CANNOT ~/.config/telegram-agents/homes line 3: not an absolute or ~/ path",
                     "CANNOT ~/.config/telegram-agents/homes line 4: not an absolute or ~/ path"]


# --------------------------------------------------------------------------- CLI

def test_cli_test_mode_line(monkeypatch, capsys, uh):
    rc, out, err = run_main(monkeypatch, capsys, ["check-token", "--user-home", str(uh)])
    assert (rc, out) == (0, [])
    assert err == "TEST MODE: kit-token check uses %s\n" % uh


def test_cli_usage_error(monkeypatch, capsys):
    rc, out, _ = run_main(monkeypatch, capsys, ["bogus"])
    assert rc == 2 and out == []


def test_cli_restores_timer_and_handler(monkeypatch, capsys, uh):
    before = signal.getsignal(signal.SIGALRM)
    run_main(monkeypatch, capsys, ["check-token", "--user-home", str(uh)])
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is before


def _blocking_read_for(path_suffix, monkeypatch):
    real = TH._read_fd

    def slow(fd, path):
        if str(path).endswith(path_suffix):
            time.sleep(5)
        return real(fd, path)
    monkeypatch.setattr(TH, "_read_fd", slow)


def test_c8_timeout_rc11(monkeypatch, capsys, uh):
    write_env(uh / ".telegram-agents", "%s=other\n" % KEY)
    write_registry(uh, ["~/later"])
    write_env(uh / "later", "%s=%s\n" % (KEY, TOKEN))
    _blocking_read_for("/.telegram-agents/env", monkeypatch)
    t = time.monotonic()
    rc, out, _ = run_main(monkeypatch, capsys, ["check-token", "--user-home", str(uh)],
                          interval=0.2)
    assert time.monotonic() - t < 3
    assert (rc, out) == (11, ["CANNOT ~/.telegram-agents/env timed out"])
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_c8_timeout_after_match_rc10(monkeypatch, capsys, uh):
    write_env(uh / "a", "%s=%s\n" % (KEY, TOKEN))
    write_env(uh / "b", "%s=other\n" % KEY)
    write_registry(uh, ["~/a", "~/b"])
    _blocking_read_for("/b/env", monkeypatch)
    rc, out, _ = run_main(monkeypatch, capsys, ["check-token", "--user-home", str(uh)],
                          interval=0.2)
    assert (rc, out) == (10, ["MATCH ~/a", "CANNOT ~/b/env timed out"])


def test_cli_isolated_from_unrelated_cwd(tmp_path, uh):
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    for py in {sys.executable, "/usr/bin/python3"}:
        if not os.path.exists(py):
            continue
        p = subprocess.run([py, "-I", str(_PATH), "check-token", "--user-home", str(uh)],
                           input=TOKEN + "\n", capture_output=True, text=True,
                           cwd=str(cwd), timeout=30, env={"PATH": "/nonexistent"})
        assert (p.returncode, p.stdout) == (0, ""), (py, p.stderr)
        assert p.stderr == "TEST MODE: kit-token check uses %s\n" % uh


def test_cli_subprocess_match_and_problem(tmp_path, uh, chmods):
    write_env(uh / "a", "%s=%s\n" % (KEY, TOKEN))
    b_env = write_env(uh / "b", "x=1\n")
    write_registry(uh, ["~/a", "~/b"])
    chmods(b_env, 0)
    for py in {sys.executable, "/usr/bin/python3"}:
        if not os.path.exists(py):
            continue
        p = subprocess.run([py, "-I", str(_PATH), "check-token", "--user-home", str(uh)],
                           input=TOKEN + "\n", capture_output=True, text=True,
                           cwd=str(tmp_path), timeout=30)
        assert p.returncode == 10, (py, p.stderr)
        assert p.stdout.splitlines() == ["MATCH ~/a", "CANNOT ~/b/env unreadable"]


# --------------------------------------------------------------------------- daemon lookup

def _no_timer_side_effects(fn):
    before = signal.getsignal(signal.SIGALRM)
    try:
        return fn()
    finally:
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) is before


def lookup(env_file, uh):
    return _no_timer_side_effects(lambda: TH.lookup_kit_env_file(str(env_file), str(uh)))


def reject_msg(env_file, problem, reason):
    return ("kit config: env_file %s cannot be verified: cannot verify against %s (%s)"
            % (env_file, problem, reason))


def test_lookup_default_home_returns_mapping(uh):
    env = write_env(uh / ".telegram-agents", 'export %s="%s"\r\n' % (KEY, TOKEN))
    assert lookup(env, uh) == {KEY: TOKEN}


def test_lookup_no_timer_after_import_and_call(uh):
    env = write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    lookup(env, uh)
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_lookup_a_default_home_unreadable_registry_passes(uh, chmods):
    env = write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    reg = write_registry(uh, ["~/kit"])
    chmods(reg, 0)
    assert lookup(env, uh) == {KEY: TOKEN}


def test_lookup_b_malformed_then_matching_line_passes(uh):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["not-a-path", "~/kit"])
    assert lookup(env, uh) == {KEY: TOKEN}


def test_lookup_c_unregistered_with_malformed_line(uh):
    env = write_env(uh / "elsewhere", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["not-a-path"])
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(
        env, "~/.config/telegram-agents/homes", "line 1: not an absolute or ~/ path")


def test_lookup_c2_unregistered_wellformed_registry(uh):
    env = write_env(uh / "elsewhere", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["~/kit"])
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/elsewhere", "not in a known kit home")


def test_lookup_unregistered_no_registry(uh, tmp_path):
    env = write_env(tmp_path / "outside", "%s=%s\n" % (KEY, TOKEN))
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, str(tmp_path / "outside"), "not in a known kit home")


def test_lookup_d_fifo_registry(uh):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    reg = uh / ".config" / "telegram-agents" / "homes"
    reg.parent.mkdir(parents=True)
    os.mkfifo(str(reg))
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(
        env, "~/.config/telegram-agents/homes", "not a regular file")


def test_lookup_e_parent_of_home_unsearchable(uh, chmods):
    env = write_env(uh / "p" / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, ["~/p/kit"])
    chmods(uh / "p", 0)
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/p", "not searchable")


def test_lookup_absolute_home_outside_user_home_unsearchable(uh, tmp_path, chmods):
    x = tmp_path / "x"
    env = write_env(x / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_registry(uh, [str(x / "kit")])
    chmods(x, 0)
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, str(x), "not searchable")


def test_lookup_f_symlink_to_deleted_dir(uh):
    os.symlink(str(uh / "deleted"), str(uh / "L"))
    write_registry(uh, ["~/L"])
    env = uh / "L" / "env"
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/L", "unreadable")


def test_lookup_g_unrelated_unsearchable_home_passes(uh, tmp_path, chmods):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    q = tmp_path / "q"
    (q / "other").mkdir(parents=True)
    write_registry(uh, [str(q / "other"), "~/kit"])
    chmods(q, 0)
    assert lookup(env, uh) == {KEY: TOKEN}


def test_lookup_g_unrelated_home_never_opened(uh, tmp_path, monkeypatch):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    write_env(uh / "zz", "%s=x\n" % KEY)
    write_registry(uh, ["~/kit", "~/zz"])
    opened = []
    real_open = os.open
    monkeypatch.setattr(TH.os, "open",
                        lambda p, f, *a, **k: (opened.append(str(p)), real_open(p, f, *a, **k))[1])
    lookup(env, uh)
    assert opened == [str(uh / ".config/telegram-agents/homes"), str(env)]


def test_lookup_h_unreadable_registry(uh, chmods):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    reg = write_registry(uh, ["~/kit"])
    chmods(reg, 0)
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/.config/telegram-agents/homes", "unreadable")


def test_lookup_dangling_registry_symlink(uh):
    env = write_env(uh / "kit", "%s=%s\n" % (KEY, TOKEN))
    d = uh / ".config" / "telegram-agents"
    d.mkdir(parents=True)
    os.symlink(str(uh / "gone"), str(d / "homes"))
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/.config/telegram-agents/homes", "unreadable")


def test_lookup_c5_home_lookup_failure(monkeypatch, tmp_path):
    def boom(uid):
        raise KeyError("no")
    monkeypatch.setattr(TH.pwd, "getpwuid", boom)
    env = tmp_path / "kit" / "env"
    with pytest.raises(TH.KitConfigError) as ei:
        TH.lookup_kit_env_file(str(env))
    assert str(ei.value) == reject_msg(env, "~", "home lookup failed")


def test_lookup_absent_literal(uh):
    (uh / ".telegram-agents").mkdir()
    env = uh / ".telegram-agents" / "env"
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == "kit config: env_file %s does not exist" % env


def test_lookup_basename_literal(uh):
    env = uh / ".telegram-agents" / "env.bak"
    write_env(uh / ".telegram-agents", "x=1\n")
    env.write_text("x=1\n")
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == "kit config: env_file %s must be named env" % env


def test_lookup_realpath_through_symlink_matches(uh, tmp_path):
    real = tmp_path / "real-kit"
    write_env(real, "%s=%s\n" % (KEY, TOKEN))
    os.symlink(str(real), str(uh / "kitlink"))
    write_registry(uh, ["~/kitlink"])
    assert lookup(real / "env", uh) == {KEY: TOKEN}
    assert lookup(uh / "kitlink" / "env", uh) == {KEY: TOKEN}


def test_lookup_fifo_env_file(uh):
    (uh / ".telegram-agents").mkdir()
    env = uh / ".telegram-agents" / "env"
    os.mkfifo(str(env))
    t = time.monotonic()
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert time.monotonic() - t < 2
    assert str(ei.value) == reject_msg(env, "~/.telegram-agents/env", "not a regular file")


def test_lookup_swap_between_stat_and_open(uh, monkeypatch):
    env = write_env(uh / ".telegram-agents", "%s=%s\n" % (KEY, TOKEN))
    real_open = os.open

    def swapping_open(path, flags, *a, **kw):
        if str(path) == str(env):
            os.unlink(path)
            os.mkfifo(path)
        return real_open(path, flags, *a, **kw)
    monkeypatch.setattr(TH.os, "open", swapping_open)
    with pytest.raises(TH.KitConfigError) as ei:
        lookup(env, uh)
    assert str(ei.value) == reject_msg(env, "~/.telegram-agents/env", "not a regular file")


def test_lookup_parser_matches_helper(uh):
    for line in ('%s="%s"' % (KEY, TOKEN), "export %s=%s" % (KEY, TOKEN),
                 "%s=%s\r" % (KEY, TOKEN)):
        env = write_env(uh / ".telegram-agents", line + "\n")
        assert lookup(env, uh)[KEY] == TOKEN
        assert check(uh) == (10, ["MATCH ~/.telegram-agents"])
