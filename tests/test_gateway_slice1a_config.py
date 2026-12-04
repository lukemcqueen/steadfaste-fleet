#!/usr/bin/env python3
"""Slice 1a — config fields (lock, on_conflict, state_dir), --check-config, the three
test-only daemon flags, the tga_homes layout switch, and the conflict / takeover
behaviour of REAL daemon subprocesses against a loopback stub Telegram endpoint.

Isolation: every fixture sets an explicit tmpdir state_dir (or FLEET_DEPLOY_HOME at a
tmpdir), --test-user-home at a tmpdir and --test-api-base at the stub on 127.0.0.1:0.
No test reaches Telegram, Postgres, the real home or the real deploy state.

Run: python3 -m pytest tests/test_gateway_slice1a_config.py -q
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))

from fleet_gateway import daemon as D          # noqa: E402

DAEMON_PY = _REPO / "ops" / "scripts" / "fleet_gateway" / "daemon.py"
TOKEN = "123456:slice1a-fleet-token"
HELD = "another telegram-agents process holds this bot"
POLLING = "another program is polling this bot"


# ── fixtures ─────────────────────────────────────────────────────────────────

def fleet_config(tmp_path, name="gateway.json", **extra) -> Path:
    cfg = {
        "backends": [{"name": "claude", "kind": "command", "command": ["/bin/echo"],
                      "session": "per_chat"}],
        "bots": [{"token_ref": "TEST_BOT_TOKEN", "channel": "telegram"}],
        "routing": {"default": "claude"},
        "secret": "s3cret",
    }
    cfg.update(extra)
    p = tmp_path / name
    p.write_text(json.dumps(cfg))
    return p


def daemon_env(tmp_path, **extra) -> dict:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home-env"),        # never the real home
        "TEST_BOT_TOKEN": TOKEN,
        "TELEGRAM_ALLOWED_USERS": "42",
        "TELEGRAM_HOME_CHANNEL": "42",
        "FLEET_DEPLOY_HOME": str(tmp_path / "deploy"),
        "TELEGRAM_PAIRING": "off",
        "PYTHONUNBUFFERED": "1",
    }
    env.update(extra)
    return env


@pytest.fixture
def gateway_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "42")
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path / "deploy"))
    monkeypatch.setenv("TELEGRAM_PAIRING", "off")
    return tmp_path


class StubTelegram:
    """A loopback Bot API stub. getUpdates answers from a script (409 or 200), then
    from `default`; every other method answers ok. Records (prefix, method)."""

    def __init__(self, script=(), default=200):
        self.script = list(script)
        self.default = default
        self.calls = []
        self.lock = threading.Lock()
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                head, _, method = path.rpartition("/")
                prefix = head.rsplit("/bot", 1)[0]
                with stub.lock:
                    stub.calls.append((prefix, method))
                    code = 200
                    if method == "getUpdates":
                        code = stub.script.pop(0) if stub.script else stub.default
                if code == 409:
                    body = {"ok": False, "error_code": 409,
                            "description": "Conflict: terminated by other getUpdates request"}
                else:
                    body = {"ok": True, "result": [] if method == "getUpdates" else True}
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def polls(self, prefix=None) -> int:
        with self.lock:
            return sum(1 for p, m in self.calls
                       if m == "getUpdates" and (prefix is None or p == prefix))

    def count(self, prefix) -> int:
        with self.lock:
            return sum(1 for p, _ in self.calls if p == prefix)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    servers = []

    def make(**kw):
        s = StubTelegram(**kw)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def spawn(tmp_path, args, env, log_name):
    log = tmp_path / log_name
    fh = open(log, "w")
    proc = subprocess.Popen([sys.executable, str(DAEMON_PY), *args], env=env,
                            stdout=fh, stderr=subprocess.STDOUT, cwd=str(tmp_path))
    fh.close()
    return proc, log


def wait_for(pred, timeout, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def check_config(path, env, *extra, timeout=60):
    return subprocess.run([sys.executable, str(DAEMON_PY), "--check-config", str(path), *extra],
                          env=env, capture_output=True, text=True, timeout=timeout)


# ── lock / on_conflict / kit values ─────────────────────────────────────────

def test_defaults_are_todays_behaviour(gateway_env):
    gw = D.build_gateway(fleet_config(gateway_env))
    assert gw.lock == "postgres" and gw.on_conflict == "exit"


@pytest.mark.parametrize("field,value", [("lock", "flie"), ("lock", "Postgres"),
                                         ("on_conflict", "standy"), ("on_conflict", "")])
def test_unknown_values_are_rejected_naming_the_field(gateway_env, field, value):
    with pytest.raises(SystemExit) as ei:
        D.build_gateway(fleet_config(gateway_env, **{field: value}))
    assert field in str(ei.value)
    r = check_config(fleet_config(gateway_env, **{field: value}), daemon_env(gateway_env))
    assert r.returncode != 0 and field in r.stderr


def test_non_kit_configs_may_choose_file_lock_and_standby(gateway_env):
    gw = D.build_gateway(fleet_config(gateway_env, lock="file", on_conflict="standby"))
    assert gw.lock == "file" and gw.on_conflict == "standby"


def test_kit_must_be_a_boolean(gateway_env):
    with pytest.raises(SystemExit) as ei:
        D.build_gateway(fleet_config(gateway_env, kit="yes"))
    assert "kit" in str(ei.value)


# ── state_dir ────────────────────────────────────────────────────────────────

def test_state_dir_absent_is_fleet_deploy_home_state(gateway_env):
    gw = D.build_gateway(fleet_config(gateway_env))
    state = gateway_env / "deploy" / "state"
    assert gw.state_dir == state
    assert gw.transport.state_path == state / "gateway-offset-TEST_BOT_TOKEN.json"
    assert gw.sessions.path == state / "gateway-sessions.json"
    assert gw.models.path == state / "gateway-models.json"


def test_explicit_state_dir_holds_the_namespaced_state(gateway_env):
    sd = gateway_env / "kit-state"
    gw = D.build_gateway(fleet_config(gateway_env, state_dir=str(sd),
                                      state_namespace="pi-0123456789ab"))
    assert gw.state_dir == sd
    assert gw.transport.state_path.parent == sd
    assert gw.sessions.path == sd / "gateway-pi-0123456789ab-sessions.json"
    assert gw.models.path == sd / "gateway-pi-0123456789ab-models.json"
    assert gw.restarts.path == sd / "gateway-pi-0123456789ab-restarts.json"
    assert not (gateway_env / "deploy").exists()


# ── --check-config ───────────────────────────────────────────────────────────

def test_check_config_fleet_postgres_config_no_psycopg_no_network_no_lock(tmp_path, stub):
    """An existing fleet config (no kit, default postgres lock, one kind: command
    backend) passes; psycopg and bot_locks stay unimported (a None sys.modules entry
    makes any import raise); the stub sees no request; no lock dir is created."""
    s = stub()
    cfg = fleet_config(tmp_path)
    uh = tmp_path / "uh"
    uh.mkdir()
    code = ("import runpy, sys; sys.modules['psycopg'] = None; sys.modules['bot_locks'] = None; "
            f"sys.argv = [{str(DAEMON_PY)!r}, '--check-config', {str(cfg)!r}, "
            f"'--test-user-home', {str(uh)!r}, '--test-api-base', {s.url!r}]; "
            f"runpy.run_path({str(DAEMON_PY)!r}, run_name='__main__')")
    r = subprocess.run([sys.executable, "-c", code], env=daemon_env(tmp_path),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "config OK" in r.stdout
    assert s.calls == []
    assert list(uh.iterdir()) == []


def test_check_config_broken_config_names_the_field(tmp_path):
    r = check_config(fleet_config(tmp_path, lock="flie"), daemon_env(tmp_path))
    assert r.returncode != 0 and "lock" in r.stderr
    r = check_config(fleet_config(tmp_path, bots=[]), daemon_env(tmp_path))
    assert r.returncode != 0 and "bots" in r.stderr


def test_check_config_existing_example_config_still_passes(tmp_path):
    # the repo's own example, unchanged (hermes backend; its env as the fleet sets it)
    example = _REPO / "ops" / "scripts" / "gateway.yaml.example"
    if not example.exists():
        pytest.skip("no gateway.yaml.example in this checkout")
    try:
        json.loads(example.read_text())
    except ValueError:
        pytest.skip("gateway.yaml.example is not JSON")
    tok = (json.loads(example.read_text()).get("bots") or [{}])[0].get("token_ref", "X")
    r = check_config(example, daemon_env(tmp_path, **{tok: TOKEN, "GATEWAY_SECRET": "s"}))
    assert r.returncode == 0, r.stderr


# ── test-only flags ──────────────────────────────────────────────────────────

def test_each_test_flag_prints_its_test_mode_line(tmp_path):
    uh = tmp_path / "uh"
    uh.mkdir()
    r = check_config(fleet_config(tmp_path), daemon_env(tmp_path),
                     "--test-user-home", str(uh), "--test-intervals", "0.1",
                     "--test-api-base", "http://127.0.0.1:9")
    assert r.returncode == 0, r.stderr
    assert f"TEST MODE: --test-user-home {uh}" in r.stderr
    assert "TEST MODE: --test-intervals 0.1" in r.stderr
    assert "TEST MODE: --test-api-base http://127.0.0.1:9" in r.stderr


@pytest.mark.parametrize("url", ["https://api.telegram.org", "http://8.8.8.8",
                                 "http://localhost.evil.example", "http://localhost:8080",
                                 "http://127.0.0.1.nip.io"])
def test_test_api_base_rejects_non_loopback_literals(tmp_path, url):
    r = check_config(fleet_config(tmp_path), daemon_env(tmp_path), "--test-api-base", url)
    assert r.returncode != 0
    assert "loopback" in r.stderr


@pytest.mark.parametrize("url", ["http://127.0.0.1:8081", "http://127.9.9.9", "http://[::1]:8081"])
def test_test_api_base_accepts_loopback_ip_literals(url):
    assert D.validate_test_api_base(url) == url


def test_test_flags_are_never_passed_by_fleet_update_or_plists():
    hits = []
    for p in [_REPO / "ops" / "scripts" / "fleet-update.sh",
              *(_REPO / "ops").rglob("*.plist*"), *(_REPO / "ops").rglob("*.service*")]:
        if p.is_file():
            text = p.read_text(errors="ignore")
            for flag in ("--test-user-home", "--test-intervals", "--test-api-base"):
                if flag in text:
                    hits.append((str(p), flag))
    assert hits == []


# ── tga_homes layout switch (no tga_homes import for fleet configs) ─────────

def test_layout_switch_repo_layout_points_at_ops_telegram_agents():
    assert D.tga_homes_path() == _REPO / "ops" / "telegram-agents" / "tga_homes.py"


@pytest.mark.parametrize("root", ["ops", "devops"])
def test_layout_switch_deploy_shaped_copy_without_git_uses_dd_parent(tmp_path, root):
    dd = tmp_path / root / "scripts" / "fleet_gateway"
    dd.mkdir(parents=True)
    assert D.tga_homes_path(dd) == tmp_path / root / "scripts" / "tga_homes.py"


def deployed_copy(tmp_path, root="deploy") -> Path:
    """A deploy-shaped copy: <root>/scripts/fleet_gateway/daemon.py + its siblings."""
    scripts = tmp_path / root / "scripts"
    shutil.copytree(_REPO / "ops" / "scripts" / "fleet_gateway", scripts / "fleet_gateway",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(_REPO / "ops" / "scripts" / "gateway_envelope.py", scripts)
    return scripts / "fleet_gateway" / "daemon.py"


def test_fleet_config_passes_from_a_deployed_copy_without_tga_homes(tmp_path):
    dpy = deployed_copy(tmp_path)
    assert not (dpy.parent.parent / "tga_homes.py").exists()
    r = subprocess.run([sys.executable, str(dpy), "--check-config", str(fleet_config(tmp_path))],
                       env=daemon_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def _kit_shaped(tmp_path, env_file) -> Path:
    ns = "pi-0123456789ab"
    cfg = {"kit": True, "lock": "file", "on_conflict": "standby",
           "state_namespace": ns, "state_dir": str(tmp_path / "kstate"),
           "env_file": str(env_file),
           "backends": [{"name": "pi", "kind": "command", "command": ["/bin/echo"]}],
           "bots": [{"token_ref": "TGA_PI_0123456789AB_BOT_TOKEN",
                     "secret_ref": "TGA_PI_0123456789AB_GATEWAY_SECRET"}]}
    p = tmp_path / "kit.json"
    p.write_text(json.dumps(cfg))
    return p


@pytest.mark.parametrize("root", ["ops", "devops"])
def test_kit_config_from_deployed_copy_missing_tga_homes_never_imports_a_decoy(tmp_path, root):
    dpy = deployed_copy(tmp_path, root=f"{root}")
    dd = dpy.parent
    marker = tmp_path / "decoy-imported"
    decoy = (dd / ".." / ".." / "telegram-agents" / "tga_homes.py").resolve()
    decoy.parent.mkdir(parents=True, exist_ok=True)
    decoy.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    uh = tmp_path / "uh"
    (uh / ".telegram-agents").mkdir(parents=True)
    r = subprocess.run([sys.executable, str(dpy), "--check-config",
                        str(_kit_shaped(tmp_path, uh / ".telegram-agents" / "env")),
                        "--test-user-home", str(uh)],
                       env=daemon_env(tmp_path), capture_output=True, text=True, timeout=60)
    expected = os.path.normpath(str(dd / ".." / "tga_homes.py"))
    assert r.returncode != 0
    assert f"kit config: cannot load tga_homes.py ({expected})" in r.stderr
    assert not marker.exists(), "the decoy was imported"


# ── conflicts: real daemons against the stub ──────────────────────────────────

def _conflict_daemon(tmp_path, s, on_conflict=None, probe="0.1"):
    extra = {"lock": "file", "state_dir": str(tmp_path / "state")}
    if on_conflict:
        extra["on_conflict"] = on_conflict
    cfg = fleet_config(tmp_path, **extra)
    uh = tmp_path / "uh"
    uh.mkdir(exist_ok=True)
    return spawn(tmp_path, ["--config", str(cfg), "--test-user-home", str(uh),
                            "--test-intervals", probe, "--test-api-base", s.url],
                 daemon_env(tmp_path), "daemon.log")


def test_standby_logs_once_per_episode_over_ten_episodes(tmp_path, stub):
    s = stub(script=([409] * 4 + [200]) * 10, default=200)
    proc, log = _conflict_daemon(tmp_path, s, on_conflict="standby")
    try:
        assert wait_for(lambda: s.polls() >= 52 or proc.poll() is not None, 60), log.read_text()
        assert proc.poll() is None, log.read_text()
    finally:
        stop(proc)
    text = log.read_text()
    assert text.count(POLLING) == 10, text
    assert "consecutive poll conflicts" not in text


def test_standby_only_409s_logs_exactly_once_and_stays_alive(tmp_path, stub):
    s = stub(default=409)
    proc, log = _conflict_daemon(tmp_path, s, on_conflict="standby")
    try:
        assert wait_for(lambda: s.polls() >= 50 or proc.poll() is not None, 60), log.read_text()
        assert proc.poll() is None, log.read_text()
    finally:
        stop(proc)
    assert log.read_text().count(POLLING) == 1


def test_fleet_style_exit_default_exits_4_after_3_conflicts(tmp_path, stub):
    s = stub(default=409)
    proc, log = _conflict_daemon(tmp_path, s, on_conflict=None)
    try:
        rc = proc.wait(timeout=60)
    finally:
        stop(proc)
    assert rc == 4, log.read_text()
    assert s.polls() == 3
    assert "3 consecutive poll conflicts" in log.read_text()


def test_two_daemons_one_token_exactly_one_polls_and_the_second_takes_over(tmp_path, stub):
    s = stub(default=200)
    uh = tmp_path / "uh"
    uh.mkdir()
    procs = []
    try:
        def start(tag):
            cfg = fleet_config(tmp_path, name=f"gw-{tag}.json", lock="file",
                               state_dir=str(tmp_path / f"state-{tag}"))
            p = spawn(tmp_path, ["--config", str(cfg), "--test-user-home", str(uh),
                                 "--test-intervals", "0.1",
                                 "--test-api-base", f"{s.url}/{tag}"],
                      daemon_env(tmp_path), f"{tag}.log")
            procs.append(p[0])
            return p

        a, alog = start("A")
        assert wait_for(lambda: s.polls("/A") >= 3, 30), alog.read_text()
        b, blog = start("B")
        assert wait_for(lambda: HELD in blog.read_text(), 30), blog.read_text()
        time.sleep(1.0)
        assert s.count("/B") == 0, "the standby daemon must not talk to Telegram at all"
        assert a.poll() is None and b.poll() is None
        stop(a)
        gone = time.monotonic()
        assert wait_for(lambda: s.polls("/B") >= 1, 10.0), blog.read_text()
        assert time.monotonic() - gone <= 10.0
        polled_a = s.polls("/A")
        time.sleep(0.5)
        assert s.polls("/A") == polled_a, "exactly one poller at a time"
    finally:
        for p in procs:
            stop(p)
    assert blog.read_text().count(HELD) == 1
    assert alog.read_text().count(HELD) == 0


def test_fleet_config_normal_build_runs_once_from_a_deployed_copy_without_tga_homes(tmp_path,
                                                                                   stub):
    s = stub(default=200)
    dpy = deployed_copy(tmp_path)
    cfg = fleet_config(tmp_path, state_dir=str(tmp_path / "state"))
    r = subprocess.run([sys.executable, str(dpy), "--config", str(cfg), "--once",
                        "--test-api-base", s.url],
                       env=daemon_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert s.polls() == 1
    assert "_fleet_gateway_tga_homes" not in r.stderr
