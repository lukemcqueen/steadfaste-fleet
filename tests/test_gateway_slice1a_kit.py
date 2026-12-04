#!/usr/bin/env python3
"""Slice 1a, P0.4 — env_file and the `kit: true` config contract, through the daemon.

The kit-home lookup itself is ops/telegram-agents/tga_homes.py (its own unit tests live
in tests/test_tga_homes.py); these tests drive it THROUGH the daemon's config build and
--check-config: the per-field kit rejections, the lookup cases (a)–(h), env precedence,
"never in os.environ", parser parity, the lock=file no-psycopg run, and a kit daemon
that stands by on 409s. Every home is a tmpdir injected via `user_home` /
`--test-user-home`; nothing reads the real ~/.telegram-agents or registry.

Run: python3 -m pytest tests/test_gateway_slice1a_kit.py -q
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))
sys.path.insert(0, str(_TESTS))

from fleet_gateway import daemon as D          # noqa: E402
import test_gateway_slice1a_config as C        # noqa: E402  (stub server, spawn helpers)

TGA = _REPO / "ops" / "telegram-agents" / "tga_homes.py"
pytestmark = pytest.mark.skipif(not TGA.exists(), reason="ops/telegram-agents/tga_homes.py absent")

NS = "pi-0123456789ab"
P = "TGA_PI_0123456789AB"
TOKEN = "987654:kit-token"
SECRET = "kit-secret"
ROOT_SKIP = pytest.mark.skipif(os.geteuid() == 0,
                               reason="chmod-based unreadable/unsearchable fixture is "
                                      "meaningless as root (root bypasses permissions)")


def env_text(**extra) -> str:
    vals = {f"{P}_BOT_TOKEN": TOKEN, f"{P}_GATEWAY_SECRET": SECRET,
            f"{P}_ALLOWED_USERS": "42", f"{P}_HOME_CHANNEL": "42"}
    vals.update(extra)
    return "".join(f"{k}={v}\n" for k, v in vals.items() if v is not None)


def kit_cfg(tmp_path, env_file, drop=(), **over) -> Path:
    cfg = {"kit": True, "lock": "file", "on_conflict": "standby",
           "state_namespace": NS, "state_dir": str(tmp_path / "kstate"),
           "env_file": str(env_file),
           "backends": [{"name": "pi", "kind": "command", "command": ["/bin/echo"]}],
           "bots": [{"token_ref": f"{P}_BOT_TOKEN", "secret_ref": f"{P}_GATEWAY_SECRET"}]}
    cfg.update(over)
    for k in drop:
        cfg.pop(k, None)
    p = tmp_path / "kit.json"
    p.write_text(json.dumps(cfg))
    return p


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A user home with the default kit home holding a valid env."""
    for k in list(os.environ):
        if k.startswith("TGA_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("TELEGRAM_PAIRING", "off")
    uh = tmp_path / "uh"
    home = uh / ".telegram-agents"
    home.mkdir(parents=True)
    (home / "env").write_text(env_text())
    return uh


def build(cfg, uh):
    return D.build_gateway(cfg, user_home=str(uh))


def rejected(cfg, uh) -> str:
    with pytest.raises(SystemExit) as ei:
        build(cfg, uh)
    return str(ei.value)


def registry(uh, *lines) -> Path:
    reg = uh / ".config" / "telegram-agents" / "homes"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("".join(f"{l}\n" for l in lines))
    return reg


# ── a valid kit config ────────────────────────────────────────────────────────

def test_valid_kit_config_builds(tmp_path, kit):
    gw = build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    assert gw.lock == "file" and gw.on_conflict == "standby"
    assert gw.transport.token == TOKEN
    assert gw.allowed_users == {"42"}
    assert gw.state_dir == tmp_path / "kstate"
    assert gw.sessions.path == tmp_path / "kstate" / f"gateway-{NS}-sessions.json"


def test_env_file_values_never_reach_os_environ(tmp_path, kit):
    build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    leaked = [k for k in os.environ if k.startswith("TGA_")]
    assert leaked == []


def test_kit_env_file_overrides_a_stale_exported_value(tmp_path, kit, monkeypatch):
    monkeypatch.setenv(f"{P}_BOT_TOKEN", "stale-exported-token")
    monkeypatch.setenv(f"{P}_ALLOWED_USERS", "999")
    gw = build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    assert gw.transport.token == TOKEN
    assert gw.allowed_users == {"42"}


def test_kit_secret_comes_from_secret_ref_not_gateway_secret(tmp_path, kit, monkeypatch):
    from fleet_gateway import agents as A
    seen = {}
    real = A.build_backends

    def spy(specs, ctx):
        seen.update(ctx)
        return real(specs, ctx)

    monkeypatch.setattr(A, "build_backends", spy)
    monkeypatch.setenv("GATEWAY_SECRET", "process-secret")
    cfg = kit_cfg(tmp_path, kit / ".telegram-agents" / "env", secret="cfgsec")
    build(cfg, kit)
    assert seen["secret"] == SECRET


def test_shared_env_with_two_namespaces_is_accepted_for_both(tmp_path, kit):
    other = "TGA_CLAUDE_ABCDEF012345"
    (kit / ".telegram-agents" / "env").write_text(env_text(**{
        f"{other}_BOT_TOKEN": "111:other", f"{other}_GATEWAY_SECRET": "o",
        f"{other}_ALLOWED_USERS": "42", f"{other}_HOME_CHANNEL": "42"}))
    env_file = kit / ".telegram-agents" / "env"
    assert build(kit_cfg(tmp_path, env_file), kit).transport.token == TOKEN
    cfg2 = kit_cfg(tmp_path, env_file, state_namespace="claude-abcdef012345",
                   bots=[{"token_ref": f"{other}_BOT_TOKEN",
                          "secret_ref": f"{other}_GATEWAY_SECRET"}])
    assert build(cfg2, kit).transport.token == "111:other"


@pytest.mark.parametrize("line", ['{k}="{t}"', "export {k}={t}", "{k}='{t}'"])
def test_daemon_and_helper_parse_the_same_token(tmp_path, kit, line):
    sys.path.insert(0, str(TGA.parent))
    try:
        import tga_homes as H
    finally:
        sys.path.remove(str(TGA.parent))
    body = env_text(**{f"{P}_BOT_TOKEN": None}) + line.format(k=f"{P}_BOT_TOKEN", t=TOKEN) + "\n"
    crlf = body.replace("\n", "\r\n")
    for text in (body, crlf):
        (kit / ".telegram-agents" / "env").write_bytes(text.encode())
        gw = build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
        assert gw.transport.token == H.parse_env(text)[f"{P}_BOT_TOKEN"] == TOKEN


def test_daemon_lookup_sets_no_alarm_and_no_sigalrm_handler(tmp_path, kit):
    before = signal.getsignal(signal.SIGALRM)
    build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is before


# ── per-field rejections ──────────────────────────────────────────────────────

@pytest.mark.parametrize("over,drop,needle", [
    ({}, ("lock",), "lock"),
    ({"lock": "postgres"}, (), "lock"),
    ({}, ("on_conflict",), "on_conflict"),
    ({"on_conflict": "exit"}, (), "on_conflict"),
    ({}, ("env_file",), "env_file"),
    ({"backends": [{"name": "esther", "kind": "hermes"}]}, (), "kind"),
    ({}, ("state_namespace",), "state_namespace"),
    ({"state_namespace": "pi-x"}, (), "state_namespace"),
    ({"state_namespace": "Pi-0123456789ab"}, (), "state_namespace"),
    ({"state_namespace": "pi_0123456789ab"}, (), "state_namespace"),
    ({"state_namespace": "pi-0123456789ab-openrouter"}, (), "state_namespace"),
    ({"bots": [{"token_ref": "TGA_NS_TELEGRAM", "secret_ref": f"{P}_GATEWAY_SECRET"}]},
     (), "token_ref"),
    ({"bots": [{"token_ref": f"{P}_BOT_TOKEN", "secret_ref": "GATEWAY_SECRET"}]},
     (), "secret_ref"),
    ({"bots": [{"token_ref": f"{P}_BOT_TOKEN"}]}, (), "secret_ref"),
    ({}, ("state_dir",), "state_dir"),
    ({"bots": [{"token_ref": f"{P}_BOT_TOKEN", "secret_ref": f"{P}_GATEWAY_SECRET"},
               {"token_ref": f"{P}_BOT_TOKEN", "secret_ref": f"{P}_GATEWAY_SECRET"}]},
     (), "exactly one bot"),
    ({"backends": [{"name": "pi", "kind": "command", "command": ["/bin/echo"]},
                   {"name": "pj", "kind": "command", "command": ["/bin/echo"]}]},
     (), "exactly one backend"),
], ids=["lock-absent", "lock-postgres", "on_conflict-absent", "on_conflict-exit",
        "env_file-absent", "hermes-backend", "ns-absent", "ns-pi-x", "ns-Pi", "ns-underscore",
        "ns-suffix", "token_ref-name", "secret_ref-name", "secret_ref-absent",
        "state_dir-absent", "two-bots", "two-backends"])
def test_kit_field_rejections(tmp_path, kit, over, drop, needle):
    msg = rejected(kit_cfg(tmp_path, kit / ".telegram-agents" / "env", drop=drop, **over), kit)
    assert needle in msg
    r = C.check_config(kit_cfg(tmp_path, kit / ".telegram-agents" / "env", drop=drop, **over),
                       C.daemon_env(tmp_path), "--test-user-home", str(kit))
    assert r.returncode != 0 and needle in r.stderr


def test_namespace_maps_to_its_env_prefix(tmp_path, kit):
    # pi-0123456789ab → TGA_PI_0123456789AB_* (the valid fixture relies on exactly this)
    assert build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit).transport.token == TOKEN


@pytest.mark.parametrize("missing,field", [("BOT_TOKEN", "token_ref"),
                                           ("GATEWAY_SECRET", "secret_ref")])
def test_ref_key_missing_from_env_file_is_rejected_even_if_exported(tmp_path, kit,
                                                                   monkeypatch, missing, field):
    key = f"{P}_{missing}"
    (kit / ".telegram-agents" / "env").write_text(env_text(**{key: None}))
    monkeypatch.setenv(key, "exported-in-the-shell")
    msg = rejected(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    assert field in msg and key in msg


@pytest.mark.parametrize("bad", ["TGA_FOO=1", "TGA_X_BOT_TOKEN=abc", "OPENROUTER_API_KEY=x"])
def test_disallowed_env_keys_are_rejected(tmp_path, kit, bad):
    (kit / ".telegram-agents" / "env").write_text(env_text() + bad + "\n")
    msg = rejected(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    assert bad.split("=")[0] in msg and "env_file" in msg


def test_env_file_not_named_env_exact_literal(tmp_path, kit):
    bak = kit / ".telegram-agents" / "env.bak"
    bak.write_text(env_text())
    assert rejected(kit_cfg(tmp_path, bak), kit) == \
        f"kit config: env_file {bak} must be named env"


def test_env_file_absent_exact_literal(tmp_path, kit):
    (kit / ".telegram-agents" / "env").unlink()
    ef = kit / ".telegram-agents" / "env"
    # a wrong token_ref too: the ABSENT rejection comes before any token_ref check
    cfg = kit_cfg(tmp_path, ef, bots=[{"token_ref": "TGA_NS_TELEGRAM"}])
    assert rejected(cfg, kit) == f"kit config: env_file {ef} does not exist"


def test_env_file_outside_a_known_kit_home_exact_literal(tmp_path, kit):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "env").write_text(env_text())
    registry(kit, str(kit / "some-other-home"))
    assert rejected(kit_cfg(tmp_path, elsewhere / "env"), kit) == (
        f"kit config: env_file {elsewhere / 'env'} cannot be verified: "
        f"cannot verify against {elsewhere} (not in a known kit home)")


def test_fifo_env_file_is_rejected_promptly(tmp_path, kit):
    ef = kit / ".telegram-agents" / "env"
    ef.unlink()
    os.mkfifo(ef)
    t0 = time.monotonic()
    r = C.check_config(kit_cfg(tmp_path, ef), C.daemon_env(tmp_path),
                       "--test-user-home", str(kit), timeout=30)
    assert r.returncode != 0 and "not a regular file" in r.stderr
    assert time.monotonic() - t0 < 20


# ── the lookup cases (a)–(h), through the daemon ─────────────────────────────

@ROOT_SKIP
def test_a_default_home_with_unreadable_registry_passes(tmp_path, kit):
    reg = registry(kit, "/nowhere")
    os.chmod(reg, 0)
    try:
        assert build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    finally:
        os.chmod(reg, 0o600)


def _registered_home(tmp_path, name="H") -> Path:
    h = tmp_path / name
    h.mkdir(parents=True)
    (h / "env").write_text(env_text())
    return h


def test_b_registered_home_after_a_malformed_line_passes(tmp_path, kit):
    h = _registered_home(tmp_path)
    registry(kit, "relative/path", str(h))
    assert build(kit_cfg(tmp_path, h / "env"), kit).transport.token == TOKEN


def test_c_unregistered_dir_with_malformed_registry_exact_literal(tmp_path, kit):
    h = _registered_home(tmp_path)
    registry(kit, "relative/path")
    msg = rejected(kit_cfg(tmp_path, h / "env"), kit)
    assert msg.startswith(f"kit config: env_file {h / 'env'} cannot be verified: "
                          "cannot verify against ~/.config/telegram-agents/homes (line 1: ")


def test_c2_unregistered_dir_well_formed_registry_exact_literal(tmp_path, kit):
    h = _registered_home(tmp_path)
    registry(kit, str(tmp_path / "other"))
    assert rejected(kit_cfg(tmp_path, h / "env"), kit) == (
        f"kit config: env_file {h / 'env'} cannot be verified: "
        f"cannot verify against {h} (not in a known kit home)")


def test_d_registry_fifo_is_rejected_naming_the_registry(tmp_path, kit):
    h = _registered_home(tmp_path)
    reg = kit / ".config" / "telegram-agents" / "homes"
    reg.parent.mkdir(parents=True)
    os.mkfifo(reg)
    msg = rejected(kit_cfg(tmp_path, h / "env"), kit)
    assert "~/.config/telegram-agents/homes (not a regular file)" in msg


@ROOT_SKIP
def test_e_unsearchable_parent_of_registered_home_is_named(tmp_path, kit):
    parent = tmp_path / "locked"
    h = _registered_home(parent, "kit")
    registry(kit, str(h))
    os.chmod(parent, 0)
    try:
        msg = rejected(kit_cfg(tmp_path, h / "env"), kit)
    finally:
        os.chmod(parent, 0o700)
    assert f"cannot verify against {parent} (not searchable)" in msg


def test_f_dangling_symlink_registry_line_is_named_unreadable(tmp_path, kit):
    gone = tmp_path / "gone"
    gone.mkdir()
    link = tmp_path / "L"
    os.symlink(gone, link)
    gone.rmdir()
    registry(kit, str(link))
    msg = rejected(kit_cfg(tmp_path, link / "env"), kit)
    assert f"cannot verify against {link} (unreadable)" in msg


@ROOT_SKIP
def test_g_unrelated_home_with_unsearchable_parent_does_not_reject(tmp_path, kit):
    h = _registered_home(tmp_path)
    locked = tmp_path / "locked"
    (locked / "x").mkdir(parents=True)
    registry(kit, str(locked / "x"), str(h))
    os.chmod(locked, 0)
    try:
        assert build(kit_cfg(tmp_path, h / "env"), kit).transport.token == TOKEN
    finally:
        os.chmod(locked, 0o700)


@ROOT_SKIP
def test_h_registered_home_with_unreadable_registry_exact_literal(tmp_path, kit):
    h = _registered_home(tmp_path)
    reg = registry(kit, str(h))
    os.chmod(reg, 0)
    try:
        assert rejected(kit_cfg(tmp_path, h / "env"), kit) == (
            f"kit config: env_file {h / 'env'} cannot be verified: "
            "cannot verify against ~/.config/telegram-agents/homes (unreadable)")
    finally:
        os.chmod(reg, 0o600)


def test_home_reached_through_a_symlinked_registry_line_matches(tmp_path, kit):
    h = _registered_home(tmp_path)
    link = tmp_path / "via-link"
    os.symlink(h, link)
    registry(kit, str(link))
    assert build(kit_cfg(tmp_path, h / "env"), kit).transport.token == TOKEN


# ── user home: injection and failure ─────────────────────────────────────────

def test_check_config_kit_passes_with_injected_home_and_fails_with_another(tmp_path, kit, stub):
    s = stub()
    cfg = kit_cfg(tmp_path, kit / ".telegram-agents" / "env")
    marker = tmp_path / "cli-ran"
    script = tmp_path / "agent.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    data = json.loads(cfg.read_text())
    data["backends"][0]["command"] = [str(script)]
    cfg.write_text(json.dumps(data))
    r = C.check_config(cfg, C.daemon_env(tmp_path), "--test-user-home", str(kit),
                       "--test-api-base", s.url)
    assert r.returncode == 0, r.stderr
    assert s.calls == [] and not marker.exists()
    assert not (kit / ".local").exists(), "--check-config must not take the lock"
    empty = tmp_path / "empty-home"
    empty.mkdir()
    r = C.check_config(cfg, C.daemon_env(tmp_path), "--test-user-home", str(empty))
    assert r.returncode != 0 and "env_file" in r.stderr


def test_check_config_kit_unresolvable_home_exact_literal(tmp_path, kit, monkeypatch, capsys):
    import pwd

    def boom(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", boom)
    monkeypatch.setattr(sys, "argv", ["daemon.py", "--check-config",
                                      str(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"))])
    with pytest.raises(SystemExit) as ei:
        D.main()
    assert str(ei.value) == f"cannot resolve the home directory of uid {os.getuid()}"


def test_kit_config_passes_from_a_deployed_shaped_copy(tmp_path, kit):
    dpy = C.deployed_copy(tmp_path)
    shutil.copy(TGA, dpy.parent.parent / "tga_homes.py")
    r = subprocess.run([sys.executable, str(dpy), "--check-config",
                        str(kit_cfg(tmp_path, kit / ".telegram-agents" / "env")),
                        "--test-user-home", str(kit)],
                       env=C.daemon_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# ── env_file precedence for FLEET configs ────────────────────────────────────

def test_fleet_env_file_fills_only_missing_keys_and_never_touches_os_environ(tmp_path,
                                                                          monkeypatch):
    monkeypatch.setenv("TEST_BOT_TOKEN", "from-process")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.delenv("TELEGRAM_HOME_CHANNEL", raising=False)
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path / "deploy"))
    monkeypatch.setenv("TELEGRAM_PAIRING", "off")
    ef = tmp_path / "fleet.env"
    ef.write_text("TEST_BOT_TOKEN=from-file\nTELEGRAM_HOME_CHANNEL=777\n")
    gw = D.build_gateway(C.fleet_config(tmp_path, env_file=str(ef)))
    assert gw.transport.token == "from-process"          # process env wins
    assert gw.transport.home_channel == "777"            # env_file fills the gap
    assert "TELEGRAM_HOME_CHANNEL" not in os.environ


# ── runtime: lock=file never imports psycopg; a kit daemon stands by ─────────

class _Stop(BaseException):
    pass


class _Fake:
    channel = "telegram"

    def __init__(self):
        self.offset = 0
        self.polls = 0

    def get_updates(self, timeout=30):
        self.polls += 1
        if self.polls >= 2:
            raise _Stop()
        return []

    def parse(self, raw):
        return None

    def send(self, envelope):
        return True


def test_kit_lock_file_run_never_imports_psycopg(tmp_path, kit, monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setitem(sys.modules, "bot_locks", None)
    gw = build(kit_cfg(tmp_path, kit / ".telegram-agents" / "env"), kit)
    gw.transport = _Fake()
    gw.test_probe_s = 0.01
    with pytest.raises(_Stop):
        gw.run_locked(user_home=str(kit))
    assert gw.transport.polls == 2
    os.close(gw._file_lock_fd)


@pytest.fixture
def stub():
    servers = []

    def make(**kw):
        s = C.StubTelegram(**kw)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def test_kit_daemon_stays_alive_on_persistent_409(tmp_path, kit, stub):
    s = stub(default=409)
    cfg = kit_cfg(tmp_path, kit / ".telegram-agents" / "env")
    proc, log = C.spawn(tmp_path, ["--config", str(cfg), "--test-user-home", str(kit),
                                   "--test-intervals", "0.1", "--test-api-base", s.url],
                        C.daemon_env(tmp_path), "kit.log")
    try:
        assert C.wait_for(lambda: s.polls() >= 20 or proc.poll() is not None, 60), log.read_text()
        assert proc.poll() is None, log.read_text()
    finally:
        C.stop(proc)
    assert log.read_text().count(C.POLLING) == 1
