"""Plan addendum M (cycle 11920): the MCP surface belongs to the fleet; Hermes is one
integration.

M1 <deploy>/mcp/servers.json (mcp_surface_manifest) · M2 `fleet mcp list|verify` and the
doctor's manifest check · M3 the Hermes adapter (gate, governance rows, --remove without
a CLI), the doctor's Hermes checks, and the static "no hermes CLI for MCP in core" test.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading

import pytest

from fleet_fixture import INSTALL, REPO

SURF = REPO / "ops" / "scripts" / "install" / "mcp-surface.inc.sh"
ADAPTER = REPO / "ops" / "scripts" / "install" / "install-hermes-mcp.sh"
FLEET = REPO / "ops" / "scripts" / "fleet" / "bin" / "fleet"
ALL = {"fleet-context", "agent-bus", "tasks", "executor", "loop-governance", "review"}
DEPLOYED = {
    "fleet-context": "scripts/fleet-context-mcp.py",
    "agent-bus": "scripts/fleet-bus-mcp.py",
    "tasks": "scripts/task-mcp.py",
    "executor": "scripts/executor-mcp.py",
    "loop-governance": "tools/loop-governance/loop-gov-mcp.py",
    "review": "tools/loop-governance/loop-gov-mcp.py",
}


def deploy_scripts(env, skip=()):
    for name, rel in DEPLOYED.items():
        if name in skip:
            continue
        p = env.deploy / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# stub server\n")


def venv_python(env):
    py = env.deploy / "venv" / "bin" / "python3"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    return py


def manifest(env, repo=""):
    return env.run(["bash", SURF, "manifest", repo])


def mf_path(env):
    return env.deploy / "mcp" / "servers.json"


def sentinel(env):
    env.deploy.mkdir(parents=True, exist_ok=True)
    (env.deploy / ".steadfaste-deploy").write_text("x\n")


# ── M1 ──────────────────────────────────────────────────────────────────────

def test_manifest_covers_the_surface_and_is_disjoint(fleet_env):
    deploy_scripts(fleet_env)
    r = manifest(fleet_env)
    assert r.returncode == 0, r.stderr
    doc = json.loads(mf_path(fleet_env).read_text())
    servers, unresolved = set(doc["mcpServers"]), set(doc["unresolved"])
    assert servers | unresolved == ALL, "every server on every host (cycle 12357)"
    assert not servers & unresolved
    assert unresolved == set()
    for name, entry in doc["mcpServers"].items():
        assert set(entry) == {"command", "args"}, "command + args only — no env key"
        assert entry["args"][0] == str(fleet_env.deploy / DEPLOYED[name])
    assert doc["mcpServers"]["review"]["args"][1:] == ["--role", "review"]
    assert doc["mcpServers"]["loop-governance"]["args"][1:] == ["--role", "loop-governance"]


def test_manifest_includes_orch_only_servers_on_an_orchestrator(fleet_env):
    fleet_env.stub("hostname", "echo moses; exit 0")
    fleet_env.stub("getent", 'echo "u:x:1:1::/home/moses:/bin/bash"; exit 0')
    deploy_scripts(fleet_env)
    assert manifest(fleet_env).returncode == 0
    doc = json.loads(mf_path(fleet_env).read_text())
    assert set(doc["mcpServers"]) | set(doc["unresolved"]) == ALL


def test_an_unresolved_server_is_listed_not_written(fleet_env):
    deploy_scripts(fleet_env, skip=("tasks",))
    assert manifest(fleet_env).returncode == 0
    doc = json.loads(mf_path(fleet_env).read_text())
    assert "tasks" not in doc["mcpServers"] and doc["unresolved"] == ["tasks"]


def test_manifest_mode_no_tmp_and_byte_identical_rerun(fleet_env):
    deploy_scripts(fleet_env)
    assert manifest(fleet_env).returncode == 0
    first = mf_path(fleet_env).read_bytes()
    assert (mf_path(fleet_env).stat().st_mode & 0o777) == 0o644
    assert manifest(fleet_env).returncode == 0
    assert mf_path(fleet_env).read_bytes() == first
    assert sorted(p.name for p in mf_path(fleet_env).parent.iterdir()) == ["servers.json"]


def test_manifest_writes_are_atomic(fleet_env):
    deploy_scripts(fleet_env)
    assert manifest(fleet_env).returncode == 0
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                json.loads(mf_path(fleet_env).read_text())
            except FileNotFoundError:
                bad.append("missing")
            except ValueError as e:
                bad.append(f"partial: {e}")

    t = threading.Thread(target=reader)
    t.start()
    inodes = []
    try:
        for _ in range(20):
            assert manifest(fleet_env).returncode == 0
            inodes.append(mf_path(fleet_env).stat().st_ino)
    finally:
        stop.set()
        t.join()
    assert bad == []
    assert all(a != b for a, b in zip(inodes, inodes[1:])), "every write is a rename"


def test_manifest_needs_no_harness_cli(fleet_env):
    deploy_scripts(fleet_env)
    for name in ("claude", "codex", "hermes", "pi", "opencode"):
        assert not (fleet_env.stubs / name).exists()
    assert manifest(fleet_env).returncode == 0


def test_fleet_update_writes_it_on_write_runs_only():
    """Every write run, --no-wire included; read-only runs write nothing (their HOME
    snapshot test, test_install_paths_fleet_update::test_read_only_modes_write_nothing,
    covers the file)."""
    src = (REPO / "ops/scripts/fleet-update.sh").read_text()
    i = src.index('bash "$_mf_inc" manifest')
    guard = src.rindex("if ! $READ_ONLY; then", 0, i)
    assert src.index("── The fleet-owned MCP manifest", guard - 2000) < guard
    assert i < src.index("$NO_WIRE && break"), "before the --no-wire harness-loop break"


def test_fleet_install_writes_the_manifest(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub_deploy(clone)
    assert fleet_env.run(["bash", clone / "ops/scripts/fleet-update.sh"]).returncode == 0
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "install"], timeout=600)
    assert "── MCP manifest" in r.stdout, r.stdout[-2000:]
    assert mf_path(fleet_env).is_file()


# ── M2 ──────────────────────────────────────────────────────────────────────

def fleet_mcp(env, *args, **kw):
    return env.run(["bash", FLEET, "mcp", *args], **kw)


def good_manifest(env):
    deploy_scripts(env)
    venv_python(env)
    assert manifest(env).returncode == 0


def test_verify_passes_on_a_good_manifest_and_list_shows_it(fleet_env):
    good_manifest(fleet_env)
    r = fleet_mcp(fleet_env, "verify")
    assert r.returncode == 0, r.stdout + r.stderr
    r = fleet_mcp(fleet_env, "list")
    assert r.returncode == 0 and "loop-governance" in r.stdout and "✓" in r.stdout


@pytest.mark.parametrize("break_it", ["missing-manifest", "script-deleted", "unresolved",
                                      "python-not-executable"])
def test_verify_fails(fleet_env, break_it):
    good_manifest(fleet_env)
    if break_it == "missing-manifest":
        mf_path(fleet_env).unlink()
    elif break_it == "script-deleted":
        (fleet_env.deploy / DEPLOYED["fleet-context"]).unlink()
    elif break_it == "unresolved":
        (fleet_env.deploy / DEPLOYED["tasks"]).unlink()
        assert manifest(fleet_env).returncode == 0
    else:
        (fleet_env.deploy / "venv/bin/python3").chmod(0o644)
    r = fleet_mcp(fleet_env, "verify")
    assert r.returncode != 0, r.stdout


def test_verify_takes_no_lock(fleet_env):
    """verify answers while the deploy mutex is held, inside `timeout 5`."""
    good_manifest(fleet_env)
    lock = fleet_env.deploy / "state" / "fleet-update.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    import fcntl
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = fleet_env.run(["timeout", "5", "bash", FLEET, "mcp", "verify"])
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)   # 124 = killed by timeout


def test_mcp_unknown_argument_exits_2(fleet_env):
    assert fleet_mcp(fleet_env, "bogus").returncode == 2


DOCTOR_RUN = (
    "import json, sys\n"
    f"sys.path.insert(0, {str(REPO / 'ops/scripts/manage')!r})\n"
    "from fleet_doctor import checks as C\n"
    "class R:\n"
    "    def __init__(self): self.rows = []\n"
    "    def add(self, n, s, d='', f=''): self.rows.append([n, s, d, f])\n"
    "r = R(); getattr(C, sys.argv[1])(r); print(json.dumps(r.rows))\n"
)


def doctor(env, fn, **kw):
    r = env.run(["python3", "-c", DOCTOR_RUN, fn], **kw)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_doctor_manifest_check_states(fleet_env):
    rows = doctor(fleet_env, "check_mcp_manifest")
    assert rows[0][1] == "SKIP" and "not deployed yet" in rows[0][2]
    sentinel(fleet_env)
    rows = doctor(fleet_env, "check_mcp_manifest")
    assert rows[0][1] == "FAIL" and rows[0][3].startswith("fleet update")
    good_manifest(fleet_env)
    assert doctor(fleet_env, "check_mcp_manifest")[0][1] == "PASS"
    (fleet_env.deploy / DEPLOYED["tasks"]).unlink()
    assert manifest(fleet_env).returncode == 0
    rows = doctor(fleet_env, "check_mcp_manifest")
    assert rows[0][1] == "FAIL" and "unresolved" in rows[0][2]


# ── M3(i) the Hermes adapter ────────────────────────────────────────────────

HERMES_CFG = """model:
  default: x
mcp_servers:
  fleet-context:
    command: /x/python3
    args:
      - /x/fleet-context-mcp.py
    enabled: true
  my-own:
    command: /usr/bin/true
    args: []
  review:
    command: /x/python3
    args:
      - /x/loop-gov-mcp.py
      - --role
      - review
plugins:
  enabled:
    - mycortex-command
"""


def hermes_cfg(env, text=HERMES_CFG, mode=0o600):
    p = env.home / ".hermes" / "config.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(mode)
    return p


def installed(env):
    clone = env.make_clone(env.home / "steadfaste-fleet", full=True)
    env.stub_deploy(clone)
    assert env.run(["bash", clone / "ops/scripts/fleet-update.sh"]).returncode == 0
    r = env.run(["bash", clone / "ops/scripts/install/paths.inc.sh", "resolve", "cli",
                 "--write=force"], extra_env={"FLEET_REPO": str(clone)})
    assert r.returncode == 0, r.stderr
    return clone


def test_fleet_uninstall_hermes_without_a_cli_edits_config_yaml(fleet_env):
    import yaml
    clone = installed(fleet_env)
    cfg = hermes_cfg(fleet_env)
    env = {"MCP_CLI_FALLBACK_DIRS": ""}
    assert "hermes" not in os.listdir(fleet_env.stubs)
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "uninstall", "hermes"],
                      extra_env=env, timeout=600)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    doc = yaml.safe_load(cfg.read_text())
    assert set(doc["mcp_servers"]) == {"my-own"}
    assert doc["plugins"] == {"enabled": ["mycortex-command"]} and doc["model"] == {"default": "x"}
    assert (cfg.stat().st_mode & 0o777) == 0o600
    backups = sorted(cfg.parent.glob("config.yaml.bak-fleet-remove-*"))
    assert len(backups) == 1
    before = cfg.read_bytes()
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "uninstall", "hermes"],
                      extra_env=env, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    assert cfg.read_bytes() == before, "second run byte-identical"
    assert sorted(cfg.parent.glob("config.yaml.bak-fleet-remove-*")) == backups, "no new backup"


def test_fleet_uninstall_hermes_with_a_cli_drives_it(fleet_env):
    clone = installed(fleet_env)
    hermes_cfg(fleet_env)
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && printf "  fleet-context  stdio\\n  my-own  stdio\\n"')
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "uninstall", "hermes"],
                      timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "hermes mcp remove fleet-context" in fleet_env.calls_of("hermes")
    assert not any("remove my-own" in c for c in fleet_env.calls_of("hermes"))


def test_adapter_install_is_gated_on_harness_allowed(fleet_env):
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && exit 0')
    venv_python(fleet_env)
    deploy_scripts(fleet_env)
    marker = fleet_env.deploy / "state" / "harness-optout" / "hermes"
    marker.parent.mkdir(parents=True)
    marker.write_text("x\n")
    r = fleet_env.run(["bash", ADAPTER])
    assert r.returncode == 0 and "not allowed on this host" in r.stdout
    assert not any(" mcp add " in f" {c} " for c in fleet_env.calls_of("hermes"))


def test_adapter_registers_the_governance_servers_from_the_deployed_copy(fleet_env):
    state = fleet_env.tmp / "hermes-registered"
    fleet_env.stub("hermes", f'''
if [ "$1 $2" = "mcp list" ]; then [ -f "{state}" ] && cat "{state}"; exit 0; fi
if [ "$1 $2" = "mcp add" ]; then printf "  %s  stdio\\n" "$3" >> "{state}"; exit 0; fi
''')
    venv_python(fleet_env)
    deploy_scripts(fleet_env)
    r = fleet_env.run(["bash", ADAPTER])
    assert r.returncode == 0, r.stdout + r.stderr
    adds = [c for c in fleet_env.calls_of("hermes") if c.startswith("hermes mcp add")]
    lg = f"{fleet_env.deploy}/tools/loop-governance/loop-gov-mcp.py"
    assert any(c.startswith("hermes mcp add loop-governance ") and f"--args {lg} --role loop-governance" in c
               for c in adds), adds
    assert any(c.startswith("hermes mcp add review ") and f"--args {lg} --role review" in c
               for c in adds), adds
    assert any(c.startswith("hermes mcp add tasks ") and f"{fleet_env.deploy}/scripts/task-mcp.py" in c
               for c in adds), adds


def _hermes_stub_with_state(fleet_env):
    state = fleet_env.tmp / "hermes-registered"
    fleet_env.stub("hermes", f'''
if [ "$1 $2" = "mcp list" ]; then [ -f "{state}" ] && cat "{state}"; exit 0; fi
if [ "$1 $2" = "mcp add" ]; then printf "  %s  stdio\\n" "$3" >> "{state}"; exit 0; fi
''')
    venv_python(fleet_env)
    deploy_scripts(fleet_env)


def test_adapter_registers_the_time_server_with_an_absolute_uvx_path(fleet_env):
    """Moved here from fleet-update.sh (core never calls the hermes CLI for MCP).
    A bare `uvx` cannot spawn under launchd's minimal PATH, so the registration
    must carry the absolute path (cycle 10682)."""
    _hermes_stub_with_state(fleet_env)
    uvx = fleet_env.stub("uvx", "exit 0")
    r = fleet_env.run(["bash", ADAPTER])
    assert r.returncode == 0, r.stdout + r.stderr
    adds = [c for c in fleet_env.calls_of("hermes") if c.startswith("hermes mcp add time ")]
    assert len(adds) == 1 and f"--command {uvx} " in adds[0] + " ", adds
    assert "mcp-server-time" in adds[0]


def test_adapter_without_uvx_warns_and_does_not_fail(fleet_env):
    """Negative control: with no uvx on the host nothing is registered under a bare
    name, the run still succeeds, and the gap is stated."""
    _hermes_stub_with_state(fleet_env)
    r = fleet_env.run(["bash", ADAPTER], extra_env={"HOME": str(fleet_env.home)})
    assert r.returncode == 0, r.stdout + r.stderr
    adds = [c for c in fleet_env.calls_of("hermes") if c.startswith("hermes mcp add time ")]
    if adds:  # a uvx on this machine's real PATH: the registration must still be absolute
        assert "--command /" in adds[0], adds
    else:
        assert "time: uvx not found" in r.stderr


def test_fleet_install_hermes_clears_the_opt_out_then_runs_the_adapter(fleet_env):
    clone = installed(fleet_env)
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && exit 0')
    marker = fleet_env.deploy / "state" / "harness-optout" / "hermes"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("x\n")
    r = fleet_env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", "install", "hermes"],
                      timeout=600)
    assert "cleared opt-out for hermes" in r.stdout, r.stdout[-2000:]
    assert not marker.exists()
    assert "register: ops/scripts/install/install-hermes-mcp.sh" in r.stdout
    assert any(c.startswith("hermes mcp list") for c in fleet_env.calls_of("hermes"))


# ── M3(iii) the doctor's Hermes checks ──────────────────────────────────────

def integration(env, **kw):
    return doctor(env, "check_hermes_mcp_integration", **kw)


def opt_out(env):
    m = env.deploy / "state" / "harness-optout" / "hermes"
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text("x\n")


def test_doctor_warns_cli_missing(fleet_env):
    hermes_cfg(fleet_env)
    rows = integration(fleet_env)
    assert rows[0][1] == "WARN"
    assert rows[0][2] == ("Hermes MCP registrations present but the hermes CLI is missing: "
                          "run `fleet uninstall hermes`")


def test_doctor_warns_opted_out(fleet_env):
    hermes_cfg(fleet_env)
    fleet_env.stub("hermes")
    opt_out(fleet_env)
    rows = integration(fleet_env)
    assert rows[0][2] == ("Hermes MCP registrations present but the hermes integration is "
                          "opted out: run `fleet install hermes` or `fleet uninstall hermes`")


def test_doctor_no_cli_and_opted_out_gives_the_first_text(fleet_env):
    hermes_cfg(fleet_env)
    opt_out(fleet_env)
    rows = integration(fleet_env)
    assert "hermes CLI is missing" in rows[0][2]


def test_doctor_allowed_with_cli_and_no_hermes_give_no_warn(fleet_env):
    assert integration(fleet_env) == [], "no ~/.hermes → nothing"
    hermes_cfg(fleet_env)
    fleet_env.stub("hermes")
    assert [r[1] for r in integration(fleet_env)] == ["PASS"]


def test_doctor_cli_resolver_looks_beyond_path(fleet_env):
    """A hermes only at $HOME/.local/bin (a fleet_cli candidate, not on PATH) is not
    "missing". MCP_CLI_FALLBACK_DIRS is left unset, as in the adapter's own resolver."""
    hermes_cfg(fleet_env)
    lb = fleet_env.home / ".local" / "bin"
    lb.mkdir(parents=True)
    (lb / "hermes").write_text("#!/bin/sh\nexit 0\n")
    (lb / "hermes").chmod(0o755)
    rows = integration(fleet_env, unset=("MCP_CLI_FALLBACK_DIRS",))
    assert not any("CLI is missing" in r[2] for r in rows), rows


def test_doctor_hermes_mcp_checks_skip_without_config(fleet_env):
    r = fleet_env.run(["python3", "-c",
                       DOCTOR_RUN.replace("getattr(C, sys.argv[1])(r)",
                                          "C.check_governance(r)"), "x"], timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    rows = json.loads(r.stdout.strip().splitlines()[-1])
    assert ["MCP servers (Hermes)", "SKIP"] == [x for x in rows if x[0] == "MCP servers (Hermes)"][0][:2]
    assert not any(x[0].startswith("MCP server (") for x in rows)


# ── M3(ii)/(v) static: core never drives the hermes CLI for MCP ─────────────

PATTERN = re.compile(r"""(?<!\w)hermes(?![-\w])["'}\s,\\]{1,40}?mcp(?![-\w])""", re.S)
CORE = (["ops/install/install.sh", "ops/install/quick-start.sh", "ops/scripts/fleet-update.sh",
         "ops/scripts/fleet/fleet.py", "ops/scripts/manage/mcp_wiring.py",
         "plugins/governance-enforcer/__init__.py"]
        + [f"ops/scripts/install/{n}" for n in ("uninstall.sh", "local-install.inc.sh",
                                                "paths.inc.sh", "prereqs.inc.sh",
                                                "repo-scan.inc.sh", "mcp-surface.inc.sh")])


def _core_files():
    files = [REPO / f for f in CORE]
    files += sorted((REPO / "ops/scripts/manage/fleet_doctor").glob("*.py"))
    files += sorted((REPO / "ops/scripts/fleet").glob("*.py"))
    return files


def test_pattern_fixtures():
    assert PATTERN.search("hermes mcp list")
    assert PATTERN.search('["hermes",\n "mcp"]')
    assert PATTERN.search('"${HERMES:-hermes}" mcp')
    assert not PATTERN.search("bash install-hermes-mcp.sh --remove")


def test_core_paths_never_invoke_the_hermes_cli_for_mcp():
    """Stated limit: a variable-held binary ("$X" mcp add) is not caught; review covers it.
    A false positive is fixed by rewording, never by an allowlist entry."""
    hits = []
    for f in _core_files():
        text = f.read_text()
        for m in PATTERN.finditer(text):
            hits.append(f"{f.relative_to(REPO)}:{text[:m.start()].count(chr(10)) + 1}")
    assert hits == [], hits


def test_lock_message_names_fleet_mcp_verify():
    src = (REPO / "plugins/governance-enforcer/__init__.py").read_text()
    assert "fleet mcp verify" in src and "fleet install <your-harness>" in src
    probe = (REPO / "ops/scripts/quality/probe-gate-logic.py").read_text()
    assert '"fleet mcp verify" in lmsg' in probe
