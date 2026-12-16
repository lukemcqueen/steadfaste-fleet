"""Every coding agent gets the same MCP surface, on every host.

Operator decision 2026-12-09 (cycle 12357): "all coding agents should be treated
similarly (as much as possible)". Before it, claude and pi registered tasks,
executor and agent-bus everywhere while codex, opencode and hermes got them only
on an orchestrator — a branch added in d9b7d1f97 to quiet doctor warnings.

The one definition is ops/scripts/install/mcp-surface.inc.sh:
  mcp_surface_lines     fleet-context, agent-bus, tasks, executor
  mcp_governance_lines  loop-governance, review (loop-gov-mcp.py --role <name>)
This test holds every harness installer, Hermes' governance block in
fleet-update.sh, the doctor and the wiring audit to that union, and pins the two
facts the safety case rests on:
  * the R0.7 data boundary lives in executor-mcp.py (a worker asking for
    data_tier 'full' is refused) — tests/test_executor_mcp.py
    ::test_policy_gate_denies_full_tier_for_worker, asserted to exist here;
  * fleet-bus-mcp.py starts (MCP initialize handshake) on a host with NO bus
    credentials, so the doctor's now-unconditional expectation of agent-bus can
    never turn a credential-less worker red at startup.

Hermetic: tmp HOME, a stripped environment, no harness CLI, no network.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INSTALL = REPO / "ops" / "scripts" / "install"
SURFACE_INC = INSTALL / "mcp-surface.inc.sh"
SURFACE = {"fleet-context", "agent-bus", "tasks", "executor"}
GOVERNANCE = {"loop-governance", "review"}
ALL = SURFACE | GOVERNANCE


def _bash_names(fn: str, home: Path, hostname: str) -> list[str]:
    """Run a surface function from the include under a stubbed hostname."""
    stub = home / "bin"
    stub.mkdir(parents=True, exist_ok=True)
    (stub / "hostname").write_text(f"#!/bin/sh\necho {hostname}\n")
    (stub / "hostname").chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{stub}:/usr/bin:/bin"}
    r = subprocess.run(["bash", "-c", f'. "{SURFACE_INC}" && {fn}'],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    return [ln.split("\t")[0] for ln in r.stdout.splitlines() if ln.strip()]


def test_the_surface_is_identical_on_an_orchestrator_and_a_worker(tmp_path):
    orch = _bash_names("mcp_surface_lines", tmp_path / "home" / "moses", "moses")
    worker = _bash_names("mcp_surface_lines", tmp_path / "w", "titus")
    assert orch == worker
    assert set(orch) == SURFACE and len(orch) == len(SURFACE)
    body = SURFACE_INC.read_text()
    fn = body[body.index("mcp_surface_lines() {"):]
    fn = fn[:fn.index("\n}\n")]
    assert "is_orchestrator" not in fn, "the surface must not depend on host role"


def test_the_governance_pair_is_defined_once(tmp_path):
    rows = subprocess.run(["bash", "-c", f'. "{SURFACE_INC}" && mcp_governance_lines'],
                          capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}).stdout
    parsed = [ln.split("\t") for ln in rows.splitlines() if ln]
    assert {p[0] for p in parsed} == GOVERNANCE
    for name, _dep, src, extra in parsed:
        assert src == "mcp-servers/loop-gov-mcp.py" and extra == f"--role {name}"


@pytest.mark.parametrize("installer", ["install-codex-mcp.sh", "install-opencode-mcp.sh"])
def test_codex_and_opencode_register_surface_and_governance_from_the_include(installer):
    src = (INSTALL / installer).read_text()
    assert "$(mcp_surface_lines)" in src and "$(mcp_governance_lines)" in src
    assert "--role loop-governance" not in src, "governance rows must come from the include"


def test_hermes_gets_the_surface_and_the_governance_pair_and_removes_nothing(tmp_path):
    src = (INSTALL / "install-hermes-mcp.sh").read_text()
    assert "$(mcp_surface_rows)" in src, "the adapter registers exactly the shared rows"
    # add mode never strips a server: `mcp remove` runs only under --remove and to repoint a
    # stale working-tree `tasks` registration (which it then re-adds).
    calls = [ln for ln in src.splitlines() if '" mcp remove ' in ln]
    assert len(calls) == 2 and 'mcp remove tasks' in calls[1], calls
    rows = subprocess.run(["bash", "-c", f'. "{SURFACE_INC}" && mcp_surface_rows'],
                          capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}).stdout
    names = {ln.split("\t")[0] for ln in rows.splitlines() if ln}
    assert GOVERNANCE <= names and SURFACE <= names, names
    # fleet-update's core no longer carries a Hermes registration loop (addendum M3(ii))
    upd = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert not re.search(r'for _lg in ', upd), "core update must not register MCP servers"


def _python_dict_keys(src: str, varname: str) -> set[str]:
    """Keys of the first `<varname> = {...}` dict literal in an embedded python block."""
    i = src.index(f"{varname} = {{")
    depth, j = 0, src.index("{", i)
    for k in range(j, len(src)):
        depth += {"{": 1, "}": -1}.get(src[k], 0)
        if depth == 0:
            break
    keys = set()
    for node in ast.parse("x = " + src[j:k + 1]).body[0].value.keys:
        keys.add(node.value)
    return keys


def test_pi_registers_exactly_the_union():
    src = (INSTALL / "install-pi-mcp.sh").read_text()
    assert _python_dict_keys(src, "GOVERNANCE") == ALL


def test_claude_registers_exactly_the_union_across_its_two_installers():
    # Claude Code: install-claude-governance.sh writes the governance pair plus
    # tasks/executor/agent-bus; install-claude-mcp.sh projects mcp_surface_lines
    # (which carries fleet-context). Together they must be the union.
    gov = (INSTALL / "install-claude-governance.sh").read_text()
    names = set(re.findall(r'^\s{4}"([a-z-]+)": server\(', gov, re.M))
    assert names, "install-claude-governance.sh server table not found — update this test"
    assert "$(mcp_surface_lines)" in (INSTALL / "install-claude-mcp.sh").read_text()
    assert names | SURFACE == ALL
    assert names <= ALL


def test_the_doctor_and_the_wiring_audit_expect_the_union_on_every_host():
    cfg = (REPO / "ops" / "scripts" / "manage" / "fleet_doctor" / "config.py").read_text()
    block = re.search(r"EXPECTED_MCP_SERVERS\s*=\s*\{(.*?)\}", cfg, re.DOTALL)
    assert set(re.findall(r'"([a-z][a-z0-9-]*)":\s*"', block.group(1))) == ALL
    for rel in ("ops/scripts/manage/fleet_doctor/config.py",
                "ops/scripts/manage/fleet_doctor/checks.py",
                "ops/scripts/manage/fleet_doctor/fix.py",
                "ops/scripts/manage/mcp_wiring.py"):
        text = (REPO / rel).read_text()
        assert "ORCH_ONLY" not in text, f"{rel} reintroduces an orchestrator-only MCP set"


def test_the_r07_boundary_is_pinned_inside_the_executor():
    src = (REPO / "tests" / "test_executor_mcp.py").read_text()
    assert "def test_policy_gate_denies_full_tier_for_worker" in src
    assert '"data_tier": "full"' in src and "_is_orchestrator\", lambda: False" in src


def test_the_bus_server_starts_without_bus_credentials(tmp_path):
    pytest.importorskip("mcp")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "AGENT_NAME": "probe"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "uniform-surface-test", "version": "1"}}}
    p = subprocess.Popen([sys.executable, str(REPO / "mcp-servers" / "fleet-bus-mcp.py")],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=env, cwd=tmp_path)
    try:
        p.stdin.write(json.dumps(init) + "\n")
        p.stdin.flush()
        line = p.stdout.readline()
    finally:
        p.kill()
        p.wait(timeout=30)
    assert line, f"no initialize reply; stderr: {p.stderr.read()[-800:]}"
    reply = json.loads(line)
    assert reply.get("id") == 1 and "serverInfo" in reply.get("result", {}), reply
