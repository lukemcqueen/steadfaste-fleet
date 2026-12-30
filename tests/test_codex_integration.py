"""Codex adapter must register shared fleet MCP surfaces without clobbering config."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import SkipTest
import shutil

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "ops/scripts/install/install-codex-mcp.sh"
REGISTRY = REPO / "ops/install/harnesses/registry.yaml"


def test_codex_adapter_runs_real_cli_api_and_has_verify_mode():
    source = INSTALLER.read_text(encoding="utf-8")
    assert "codex mcp add" in source
    assert "--verify" in source
    assert "NOT IMPLEMENTED" not in source
    assert "codex mcp list --json" in source


def test_codex_registry_declares_context_governance_and_deployed_skills():
    text = REGISTRY.read_text(encoding="utf-8")
    block = text.split("  - name: codex\n", 1)[1].split("  # ── Required agent set", 1)[0]
    for capability in ("context:", "governance:", "skills:"):
        assert capability in block, f"Codex registry missing {capability}"
    assert "install-codex-mcp.sh" in block
    assert "adapter: deploy" in block
    assert "register: ops/scripts/fleet-update.sh" in block
    assert "tests/test_agent_skills_publish.py::test_root_mode_publishes_a_pointer_plainly_visible" in block
    assert "tests/test_harness_session_id_env.py::test_no_env_falls_back_to_the_per_repo_file" in block
    assert "tests/test_codex_integration.py::test_codex_cli_json_compatibility_in_isolated_home" in block


def test_codex_installer_adds_missing_servers_and_is_idempotent(tmp_path):
    """A second invocation must not duplicate native Codex registrations."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "servers.json"
    fake = bin_dir / "codex"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
p = os.environ["CODEX_TEST_STATE"]
try: rows = json.load(open(p))
except FileNotFoundError: rows = []
# JSON response fixture mirrors openai/codex mcp_cmd.rs at commit
# 88abbf58cec9843a7cebe250d71146314ebbcf1a; Codex is not installed here.
def transport(r):
    return {"type": "stdio", "command": r["command"], "args": r["args"],
            "env": r["env"], "env_vars": [], "cwd": None}
def list_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "startup_timeout_sec": None, "tool_timeout_sec": None,
            "auth_status": "unsupported"}
def get_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "enabled_tools": None, "disabled_tools": None,
            "startup_timeout_sec": None, "tool_timeout_sec": None}
a = sys.argv[1:]
if a[:2] == ["mcp", "list"]:
    hide_name = os.environ.get("CODEX_HIDE_NAME")
    marker = os.environ.get("CODEX_HIDE_MARKER")
    hidden = bool(hide_name and marker and os.path.exists(marker))
    visible = [r for r in rows if not (hidden and r["name"] == hide_name)]
    print(json.dumps([list_view(r) for r in visible])); raise SystemExit(0)
if a[:2] == ["mcp", "add"]:
    name = a[2]
    if any(r["name"] == name for r in rows): raise SystemExit(1)
    split = a.index("--")
    command = a[split + 1]
    args = a[split + 2:]
    env_args = {a[i + 1].split("=", 1)[0]: a[i + 1].split("=", 1)[1]
                for i, item in enumerate(a) if item == "--env" and i + 1 < len(a)}
    rows.append({"name": name, "command": command, "args": args, "env": env_args})
    json.dump(rows, open(p, "w"))
    marker = os.environ.get("CODEX_HIDE_MARKER")
    if os.environ.get("CODEX_HIDE_NAME") == name and marker:
        open(marker, "w").close()
    raise SystemExit(0)
if a[:2] == ["mcp", "get"]:
    for r in rows:
        if r["name"] == a[2]: print(json.dumps(get_view(r))); raise SystemExit(0)
    raise SystemExit(1)
raise SystemExit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    env = os.environ.copy()
    env.update({"PATH": f"{bin_dir}:{env['PATH']}", "CODEX_TEST_STATE": str(state),
                "HOME": str(tmp_path), "FLEET_PYTHON": str(Path(sys.executable)),
                "AGENT_NAME": "codex-test", "REPO_ROOT": str(REPO)})
    first = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                           capture_output=True, timeout=60)
    assert first.returncode == 0, first.stdout + first.stderr
    rows = json.loads(state.read_text(encoding="utf-8"))
    assert rows and any(row["name"] == "fleet-context" for row in rows), rows
    assert all("CODEX_SESSION_ID" not in row.get("env", {}) for row in rows), rows
    count = len(rows)
    second = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                            capture_output=True, timeout=60)
    assert second.returncode == 0, second.stdout + second.stderr
    assert len(json.loads(state.read_text(encoding="utf-8"))) == count

    state.write_text("[]", encoding="utf-8")
    hidden_marker = tmp_path / "hide-after-add"
    env["CODEX_HIDE_NAME"] = "fleet-context"
    env["CODEX_HIDE_MARKER"] = str(hidden_marker)
    hidden = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                            capture_output=True, timeout=60)
    assert hidden.returncode != 0, hidden.stdout + hidden.stderr
    assert "registration list verification failed" in hidden.stderr
    assert json.loads(state.read_text(encoding="utf-8"))[0]["name"] == "fleet-context"


def test_codex_check_is_read_only_and_verify_fails_on_missing_servers(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "servers.json"
    state.write_text("[]", encoding="utf-8")
    fake = bin_dir / "codex"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
rows = json.load(open(os.environ["CODEX_TEST_STATE"]))
if sys.argv[1:3] == ["mcp", "list"]: print(json.dumps(rows)); raise SystemExit(0)
if sys.argv[1:3] == ["mcp", "get"]: raise SystemExit(1)
if sys.argv[1:3] == ["mcp", "add"]: raise SystemExit(91)
raise SystemExit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    env = os.environ.copy()
    env.update({"PATH": f"{bin_dir}:{env['PATH']}", "CODEX_TEST_STATE": str(state),
                "HOME": str(tmp_path), "FLEET_PYTHON": str(Path(sys.executable)),
                "AGENT_NAME": "codex-test", "REPO_ROOT": str(REPO)})
    checked = subprocess.run(["bash", str(INSTALLER), "--check"], env=env,
                             text=True, capture_output=True, timeout=60)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == []
    verified = subprocess.run(["bash", str(INSTALLER), "--verify"], env=env,
                              text=True, capture_output=True, timeout=60)
    assert verified.returncode != 0, verified.stdout + verified.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == []


def test_codex_installer_refuses_incompatible_existing_registration(tmp_path):
    """Existing entries are never clobbered, including malformed env data."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "servers.json"
    cases = [
        {"name": "fleet-context", "command": "/wrong/python", "args": ["context.py"],
         "env": {"AGENT_NAME": "codex-test"}},
        {"name": "fleet-context", "command": "python", "args": ["wrong.py"],
         "env": {"AGENT_NAME": "codex-test"}},
        {"name": "fleet-context", "command": "python", "args": ["context.py"],
         "env": {"AGENT_NAME": "other-agent"}},
        {"name": "fleet-context", "command": "python", "args": ["context.py"],
         "env": "not-a-map"},
        {"name": "fleet-context", "command": "python", "args": ["context.py"],
         "env": None},
        {"name": "fleet-context", "command": "python", "args": ["context.py"],
         "env": []},
    ]
    fake = bin_dir / "codex"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
p = os.environ["CODEX_TEST_STATE"]
rows = json.load(open(p))
# JSON response fixture mirrors openai/codex mcp_cmd.rs at commit
# 88abbf58cec9843a7cebe250d71146314ebbcf1a; Codex is not installed here.
def transport(r):
    return {"type": "stdio", "command": r["command"], "args": r["args"],
            "env": r["env"], "env_vars": [], "cwd": None}
def list_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "startup_timeout_sec": None, "tool_timeout_sec": None,
            "auth_status": "unsupported"}
def get_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "enabled_tools": None, "disabled_tools": None,
            "startup_timeout_sec": None, "tool_timeout_sec": None}
a = sys.argv[1:]
if a[:2] == ["mcp", "list"]:
    print(json.dumps([list_view(r) for r in rows])); raise SystemExit(0)
if a[:2] == ["mcp", "get"]:
    for r in rows:
        if r["name"] == a[2]: print(json.dumps(get_view(r))); raise SystemExit(0)
    raise SystemExit(1)
if a[:2] == ["mcp", "add"]:
    name = a[2]
    if any(r["name"] == name for r in rows): raise SystemExit(1)
    split = a.index("--")
    env_args = {a[i + 1].split("=", 1)[0]: a[i + 1].split("=", 1)[1]
                for i, item in enumerate(a) if item == "--env" and i + 1 < len(a)}
    rows.append({"name": name, "command": a[split + 1], "args": a[split + 2:], "env": env_args})
    json.dump(rows, open(p, "w")); raise SystemExit(0)
raise SystemExit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    env = os.environ.copy()
    env.update({"PATH": f"{bin_dir}:{env['PATH']}", "CODEX_TEST_STATE": str(state),
                "HOME": str(tmp_path), "FLEET_PYTHON": str(Path(sys.executable)),
                "AGENT_NAME": "codex-test", "REPO_ROOT": str(REPO)})

    matching_state = tmp_path / "matching-servers.json"
    matching_state.write_text("[]", encoding="utf-8")
    env["CODEX_TEST_STATE"] = str(matching_state)
    seeded = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                            capture_output=True, timeout=60)
    assert seeded.returncode == 0, seeded.stdout + seeded.stderr
    # The other servers are registered already, so that each case is about the wrong one and does not add six more.
    others = [r for r in json.loads(matching_state.read_text(encoding="utf-8")) if r["name"] != "fleet-context"]

    for index, original in enumerate(cases):
        case_state = tmp_path / f"servers-{index}.json"
        case_state.write_text(json.dumps([original, *others]), encoding="utf-8")
        env["CODEX_TEST_STATE"] = str(case_state)
        result = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                                capture_output=True, timeout=60)
        assert result.returncode != 0, result.stdout + result.stderr
        final_rows = json.loads(case_state.read_text(encoding="utf-8"))
        assert final_rows[0] == original
        assert "fleet-context" in result.stderr

        case_state.write_text(json.dumps([original, *others]), encoding="utf-8")
        checked = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                                 capture_output=True, timeout=60)
        assert checked.returncode != 0, checked.stdout + checked.stderr
        assert json.loads(case_state.read_text(encoding="utf-8")) == [original, *others]

    env["CODEX_TEST_STATE"] = str(matching_state)
    before_check = matching_state.read_bytes()
    checked = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                             capture_output=True, timeout=60)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert matching_state.read_bytes() == before_check

    rows = json.loads(matching_state.read_text(encoding="utf-8"))
    context = next(row for row in rows if row["name"] == "fleet-context")
    context["env"]["USER_OPTION"] = "preserve-me"
    matching_state.write_text(json.dumps(rows), encoding="utf-8")
    before_check = matching_state.read_bytes()
    checked = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                             capture_output=True, timeout=60)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "already registered" in checked.stdout
    assert matching_state.read_bytes() == before_check

    # review finding, loop-governance cycle 15372: the SAME extra-env tolerance must hold in add mode, not only
    # --check — an otherwise matching registration with extra env is reported as
    # already-registered and its extra entries survive untouched.
    added = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                           capture_output=True, timeout=60)
    assert added.returncode == 0, added.stdout + added.stderr
    assert "already registered" in added.stdout
    assert matching_state.read_bytes() == before_check
    after = json.loads(matching_state.read_text(encoding="utf-8"))
    assert len(after) == len(rows), "add mode duplicated an existing registration"
    assert next(r for r in after if r["name"] == "fleet-context")["env"][
        "USER_OPTION"] == "preserve-me"

    rows = json.loads(matching_state.read_text(encoding="utf-8"))
    context = next(row for row in rows if row["name"] == "fleet-context")
    context["enabled"] = False
    matching_state.write_text(json.dumps(rows), encoding="utf-8")
    disabled_bytes = matching_state.read_bytes()
    disabled = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                              capture_output=True, timeout=60)
    assert disabled.returncode != 0, disabled.stdout + disabled.stderr
    assert "disabled" in disabled.stderr
    assert matching_state.read_bytes() == disabled_bytes


def test_codex_partial_add_failure_is_reported_and_exits_nonzero(tmp_path):
    """review finding, loop-governance cycle 15372: one failing `mcp add` must not be reported as registered.

    The adapter must return nonzero, name the failing surface on stderr, and keep
    claiming nothing about it — the other surfaces still register, so a partial
    failure is visible rather than silently swallowed.
    """
    env, state = _fake_codex_env(tmp_path)
    env["AGENT_NAME"] = "codex-test"
    # `review` is registered on EVERY host; the old target is orchestrator-only,
    # so failing it on a worker host exercised nothing (2026-12-03).
    env["CODEX_FAIL_ADD"] = "review"
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=120)
    assert run.returncode != 0, run.stdout + run.stderr
    assert "review" in run.stderr, run.stdout + run.stderr
    assert "1 failed" in run.stdout, run.stdout
    # The failing surface is absent; the others registered.
    names = {row["name"] for row in json.loads(state.read_text(encoding="utf-8"))}
    assert "review" not in names, names
    assert "fleet-context" in names, names
    assert "review: registered and read back" not in run.stdout, run.stdout


def test_codex_registry_presence_does_not_depend_on_the_default_config_path():
    """review finding, loop-governance cycle 15372: presence must survive a non-default $CODEX_HOME.

    The installer honours $CODEX_HOME, so a user-scoped config may live outside
    ~/.codex. Presence is what makes "unwired" a fault, so it must key on the CLI
    being on PATH too — never on the default config path alone.
    """
    if importlib.util.find_spec("yaml") is None:
        pytest.skip("no yaml module — cannot read the registry here")
    import yaml

    registry = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    entry = next(h for h in registry["harnesses"] if h["name"] == "codex")
    probes = entry["presence"]
    assert "cmd:codex" in probes, probes
    # The default config path may be declared, but never as the ONLY probe.
    assert len(probes) > 1, probes


def test_codex_cli_json_compatibility_in_isolated_home(tmp_path):
    """Exercise the real CLI when installed; never touches the user's CODEX_HOME.

    review finding, loop-governance cycle 15372: this is the committed compatibility check against Codex's ACTUAL
    argument parser and JSON shape. It pins the parts a fake CLI can only assume:
    the `--env KEY=VALUE` placement before `--` round-trips the exact value, the
    role flags after the script survive, and every registered transport reads
    back as an enabled stdio server.
    """
    if shutil.which("codex") is None:
        raise SkipTest("Codex CLI not installed; upstream-source-shaped fixture covers local adapter tests")
    env = os.environ.copy()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(parents=True, exist_ok=True)
    env.update({
        "HOME": str(tmp_path),
        "CODEX_HOME": str(codex_home),
        "FLEET_PYTHON": str(Path(sys.executable)),
        "AGENT_NAME": "codex-compat-test",
        "REPO_ROOT": str(REPO),
    })
    installed = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                               capture_output=True, timeout=300)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    config_path = Path(env["CODEX_HOME"]) / "config.toml"
    assert config_path.is_file(), f"Codex did not use isolated CODEX_HOME: {config_path}"
    # review finding, loop-governance cycle 15372: prove the isolation is real in BOTH directions — the default home
    # was not written to. Without this, "honours CODEX_HOME" is unverified.
    assert not (tmp_path / ".codex" / "config.toml").exists(), \
        "the installer touched the DEFAULT Codex home despite CODEX_HOME being set"
    verified = subprocess.run(["bash", str(INSTALLER), "--verify"], env=env, text=True,
                              capture_output=True, timeout=300)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert not (tmp_path / ".codex" / "config.toml").exists(), \
        "--verify touched the DEFAULT Codex home despite CODEX_HOME being set"

    listed = subprocess.run(["codex", "mcp", "list", "--json"], env=env, text=True,
                            capture_output=True, timeout=120)
    assert listed.returncode == 0, listed.stdout + listed.stderr
    entries = json.loads(listed.stdout)
    assert isinstance(entries, list)
    assert {entry["name"] for entry in entries} >= {
        "fleet-context", "loop-governance", "review"}

    def read_back(name):
        out = subprocess.run(["codex", "mcp", "get", name, "--json"], env=env,
                             text=True, capture_output=True, timeout=120)
        assert out.returncode == 0, out.stdout + out.stderr
        return json.loads(out.stdout)

    server = read_back("fleet-context")
    assert server["transport"]["type"] == "stdio"
    assert server["transport"]["command"] == str(Path(sys.executable))
    assert server["transport"]["args"]
    # `--env KEY=VALUE` round-trips the exact value through Codex's parser.
    assert server["transport"]["env"]["AGENT_NAME"] == "codex-compat-test"
    assert server["enabled"] is True

    # The role flags that follow the script survive the `--` boundary intact.
    assert read_back("loop-governance")["transport"]["args"][1:] == [
        "--role", "loop-governance"]
    assert read_back("review")["transport"]["args"][1:] == ["--role", "review"]


FAKE_CODEX = '''#!/usr/bin/env python3
import json, os, sys
p = os.environ["CODEX_TEST_STATE"]
try:
    rows = json.load(open(p))
except FileNotFoundError:
    rows = []
def transport(r):
    return {"type": "stdio", "command": r["command"], "args": r["args"],
            "env": r["env"], "env_vars": [], "cwd": None}
def list_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "startup_timeout_sec": None, "tool_timeout_sec": None, "auth_status": "unsupported"}
def get_view(r):
    return {"name": r["name"], "enabled": r.get("enabled", True), "transport": transport(r),
            "enabled_tools": None, "disabled_tools": None,
            "startup_timeout_sec": None, "tool_timeout_sec": None}
a = sys.argv[1:]
if a[:2] == ["mcp", "list"]:
    print(json.dumps([list_view(r) for r in rows])); raise SystemExit(0)
if a[:2] == ["mcp", "get"]:
    for r in rows:
        if r["name"] == a[2]: print(json.dumps(get_view(r))); raise SystemExit(0)
    raise SystemExit(1)
if a[:2] == ["mcp", "add"]:
    name = a[2]
    if os.environ.get("CODEX_FAIL_ADD") == name: raise SystemExit(9)
    if any(r["name"] == name for r in rows): raise SystemExit(1)
    split = a.index("--")
    env_args = {a[i + 1].split("=", 1)[0]: a[i + 1].split("=", 1)[1]
                for i, item in enumerate(a) if item == "--env" and i + 1 < len(a)}
    rows.append({"name": name, "command": a[split + 1], "args": a[split + 2:], "env": env_args})
    json.dump(rows, open(p, "w"))
    raise SystemExit(0)
raise SystemExit(2)
'''


def _fake_codex_env(tmp_path):
    """A fake Codex CLI + isolated HOME so the installer runs without the real tool."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "codex"
    fake.write_text(FAKE_CODEX, encoding="utf-8")
    fake.chmod(0o755)
    state = tmp_path / "servers.json"
    state.write_text("[]", encoding="utf-8")
    env = os.environ.copy()
    env.update({"PATH": f"{bin_dir}:{env['PATH']}", "CODEX_TEST_STATE": str(state),
                "HOME": str(tmp_path), "FLEET_PYTHON": str(Path(sys.executable)),
                "REPO_ROOT": str(REPO)})
    env.pop("AGENT_NAME", None)
    return env, state


def _shared_surface_names(env):
    """Ask the shared include which surfaces exist — never hardcode the list here."""
    script = f'. "{REPO}/ops/scripts/install/mcp-surface.inc.sh"; mcp_surface_lines'
    out = subprocess.run(["bash", "-c", script], env=env, text=True,
                         capture_output=True, timeout=60, check=True).stdout
    names = [line.split("\t")[0] for line in out.splitlines() if line.strip()]
    return names + ["loop-governance", "review"]


def test_codex_installer_registers_the_whole_shared_surface(tmp_path):
    """review finding, loop-governance cycle 15372: prove every shared surface row survives the tab-delimited handoff.

    The shell builds SURFACE_LINES as `name<TAB>script<TAB>extra` and the Python
    half re-splits it. A row silently dropped by that handoff would still leave
    the idempotence test green (it only looked for fleet-context), so pin the
    COMPLETE set — derived from mcp-surface.inc.sh, not copied into this file.
    """
    env, state = _fake_codex_env(tmp_path)
    env["AGENT_NAME"] = "codex-test"
    expected = _shared_surface_names(env)
    assert len(expected) > 1, expected  # a one-row surface would not prove the split

    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr
    rows = json.loads(state.read_text(encoding="utf-8"))
    assert {row["name"] for row in rows} == set(expected), (rows, expected)

    for row in rows:
        assert row["command"] == str(Path(sys.executable)), row
        assert row["env"].get("AGENT_NAME") == "codex-test", row
        # Every registered script must be a real file on disk.
        assert Path(row["args"][0]).is_file(), row
    # The two role-separated governance servers carry their role flag through.
    roles = {row["name"]: row["args"][1:] for row in rows
             if row["name"] in ("loop-governance", "review")}
    assert roles["loop-governance"] == ["--role", "loop-governance"], roles
    assert roles["review"] == ["--role", "review"], roles


def test_codex_installer_agent_env_fallback_edges(tmp_path):
    """review finding, loop-governance cycle 15372: the documented agent.env path fails closed and picks the first entry."""
    # (a) agent.env without an AGENT_NAME assignment, and no AGENT_NAME env var.
    env, state = _fake_codex_env(tmp_path)
    fleet_dir = tmp_path / ".steadfaste-fleet"
    fleet_dir.mkdir()
    agent_env = fleet_dir / "agent.env"
    agent_env.write_text("SOMETHING_ELSE=1\n", encoding="utf-8")
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=90)
    assert run.returncode == 1, run.stdout + run.stderr
    assert "AGENT_NAME unavailable" in run.stderr, run.stdout + run.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == []

    # (b) two AGENT_NAME lines: the first one wins, and registration uses it.
    agent_env.write_text("AGENT_NAME=first-agent\nAGENT_NAME=second-agent\n", encoding="utf-8")
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr
    rows = json.loads(state.read_text(encoding="utf-8"))
    assert rows, run.stdout
    assert all(row["env"].get("AGENT_NAME") == "first-agent" for row in rows), rows

    # (c) a quoted assignment resolves like os-config.sh::ensure_agent_identity
    # does (quotes stripped), so the two readers never disagree on identity.
    state.write_text("[]", encoding="utf-8")
    agent_env.write_text('AGENT_NAME="quoted-agent"\n', encoding="utf-8")
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr
    rows = json.loads(state.read_text(encoding="utf-8"))
    assert all(row["env"].get("AGENT_NAME") == "quoted-agent" for row in rows), rows


@pytest.mark.parametrize("bad_name", [
    "has space",          # whitespace would split Codex's --env KEY=VALUE token
    "--dangerously",      # option-like text must never reach the CLI as a value
    "-leading-hyphen",
    "agent;rm -rf /",     # shell metacharacters
    "agent$(whoami)",
    "quote'inside",
    'quote"inside',
    "line\nbreak",        # newline in the assignment
    "a" * 65,             # exceeds the fleet's 64-char agent-name limit
])
def test_codex_installer_rejects_unsafe_agent_name(tmp_path, bad_name):
    """review finding, loop-governance cycle 15372 (findings 1 and 2): an unsafe AGENT_NAME is refused, never handed to codex mcp add.

    AGENT_NAME is interpolated into Codex's `--env KEY=VALUE` argument, so a
    value carrying spaces, quotes, metacharacters, or option-like leading text
    must fail closed before any registration is attempted.
    """
    env, state = _fake_codex_env(tmp_path)
    env["AGENT_NAME"] = bad_name
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=90)
    assert run.returncode == 1, run.stdout + run.stderr
    assert "not a valid agent name" in run.stderr, run.stdout + run.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == []


def _installer_accepts(tmp_path, name):
    """True when the installer's own validation lets this AGENT_NAME through.

    Both refusal paths count as rejection: an empty/whitespace value reports
    "AGENT_NAME unavailable", a malformed one reports "not a valid agent name".
    """
    env, state = _fake_codex_env(tmp_path)
    env["AGENT_NAME"] = name
    # --check validates the name exactly as an install does, and does not register every server for each name
    run = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                         capture_output=True, timeout=90)
    if "not a valid agent name" in run.stderr or "AGENT_NAME unavailable" in run.stderr:
        return False
    assert run.returncode == 0, run.stdout + run.stderr
    return True


def test_codex_agent_name_rule_matches_fleet_validator(tmp_path):
    """review finding, loop-governance cycle 15372: pin the installer's rule against the fleet's own validator.

    The comment claims the charset/length rule comes from
    fleet-agent-manager.py::_validate_agent_name. Assert that against the real
    function rather than a copied regex, and pin the ONE deliberate difference:
    the installer does not case-fold, because os-config.sh's read does not either
    and identity must not change between git authorship and MCP registration.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "fleet_agent_manager", REPO / "ops/scripts/manage/fleet-agent-manager.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    validate = module._validate_agent_name

    accepted = ["esther", "moses", "a", "a" * 64, "agent-1", "agent_2", "Agent"]
    rejected_by_both = ["", "   ", "has space", "semi;colon", "dollar$sign",
                        "quote'x", 'quote"x', "line\nbreak", "a" * 65]
    # The installer's ONE addition over the fleet rule: a leading hyphen is
    # refused so option-like text can never reach Codex's parser as a value.
    rejected_by_installer_only = ["-lead", "--dangerously"]

    for name in accepted:
        validate(name)  # the fleet validator accepts it too
        assert _installer_accepts(tmp_path, name), f"installer rejected {name!r}"
    for name in rejected_by_both:
        with pytest.raises(ValueError):
            validate(name)
        assert not _installer_accepts(tmp_path, name), f"installer accepted {name!r}"
    for name in rejected_by_installer_only:
        validate(name)  # the fleet validator would allow this
        assert not _installer_accepts(tmp_path, name), f"installer accepted {name!r}"

    # Deliberate difference: the validator normalises case, the installer does not
    # (identity must not change between git authorship and MCP registration).
    assert validate("Esther") == "esther"
    assert _installer_accepts(tmp_path, "Esther")


def test_codex_check_exits_nonzero_on_incompatible_registration(tmp_path):
    """review finding, loop-governance cycle 15372: --check is informational about MISSING surfaces, never about
    mismatched ones.

    A pre-existing registration whose command/args/AGENT_NAME differ from the
    fleet's is a FAILURE in every mode (exit 1, entry untouched) — the
    informational exit-0 path applies only to surfaces that are simply absent.
    """
    env, state = _fake_codex_env(tmp_path)
    env["AGENT_NAME"] = "codex-test"
    state.write_text(json.dumps([
        {"name": "fleet-context", "command": "/wrong/python",
         "args": ["/wrong.py"], "env": {"AGENT_NAME": "codex-test"}},
    ]), encoding="utf-8")
    before = state.read_bytes()

    checked = subprocess.run(["bash", str(INSTALLER), "--check"], env=env, text=True,
                             capture_output=True, timeout=90)
    assert checked.returncode == 1, checked.stdout + checked.stderr
    assert "could not verify existing registration" in checked.stderr
    assert "1 failed" in checked.stdout, checked.stdout
    assert state.read_bytes() == before


def test_codex_presence_gate_is_a_noop_not_a_failure(tmp_path):
    """review finding, loop-governance cycle 15372: with no Codex CLI the adapter exits 0 in EVERY mode, and says so.

    This is deliberate adapter semantics (a host without the harness is not a
    fault, so fleet-update.sh's harness loop can run everywhere) — which is why
    absence is surfaced by `fleet harness verify codex` / the registry's
    `presence:` declaration instead of by this exit code.
    """
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    env = os.environ.copy()
    env.update({"PATH": f"{empty_bin}:/usr/bin:/bin", "HOME": str(tmp_path),
                "AGENT_NAME": "codex-test", "REPO_ROOT": str(REPO),
                # no /opt/homebrew or /usr/local fallback: model a host WITHOUT codex
                "MCP_CLI_FALLBACK_DIRS": ""})
    for mode in ([], ["--check"], ["--verify"]):
        run = subprocess.run(["bash", str(INSTALLER), *mode], env=env, text=True,
                             capture_output=True, timeout=90)
        assert run.returncode == 0, (mode, run.stdout + run.stderr)
        assert "nothing to wire, nothing verified" in run.stdout, (mode, run.stdout)
        assert "not found on PATH" in run.stdout, (mode, run.stdout)


FLEET_VENV_PY = Path.home() / ".steadfaste-fleet/venv/bin/python3"


def test_registered_transports_answer_mcp_calls(tmp_path):
    """review finding, loop-governance cycle 15372 (findings 1 and 2): the registered transports really speak MCP.

    Runs WITHOUT Codex — the registration comes from the fake CLI, then each
    registered transport is spawned directly by an MCP stdio client. This is the
    reproducible check the Codex-conditional test cannot be on a host without the
    CLI: it proves initialize + tools/list for every surface, and that the
    governance server answers a read-only call (`config_show`).

    Uses the installer's own documented default interpreter (the deployed fleet
    venv) so the servers get their real dependencies; skips when that deployment
    is absent, exactly like the fleet adapters do.
    """

    if importlib.util.find_spec("mcp") is None:
        pytest.skip("this interpreter has no mcp SDK — nothing to assert about using it")
    if not FLEET_VENV_PY.is_file():
        pytest.skip(f"no deployed fleet venv at {FLEET_VENV_PY} — the adapters are not deployed here")

    from mcp import ClientSession
    from mcp.client.stdio import stdio_client, StdioServerParameters

    env, state = _fake_codex_env(tmp_path)
    # The installer's documented default is ${HOME}/.steadfaste-fleet/venv — but
    # the fake env points HOME at tmp_path, so that default did not exist there and
    # the installer fell back to a python3 without `mcp`: every transport died on
    # initialize (2026-12-03). Hand it the SAME deployed venv by name.
    env["FLEET_PYTHON"] = str(FLEET_VENV_PY)
    env["AGENT_NAME"] = "codex-test"
    run = subprocess.run(["bash", str(INSTALLER)], env=env, text=True,
                         capture_output=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    rows = json.loads(state.read_text(encoding="utf-8"))
    assert len(rows) > 1, rows

    async def probe(row):
        params = StdioServerParameters(
            command=row["command"], args=row["args"],
            env={**os.environ, **row["env"]}, cwd=None)
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), timeout=60)
                    tools = await asyncio.wait_for(session.list_tools(), timeout=60)
                    return [tool.name for tool in tools.tools]

    async def probe_all():
        results = {}
        for row in rows:
            results[row["name"]] = await probe(row)
        return results

    tools_by_server = asyncio.run(probe_all())
    for name, tools in tools_by_server.items():
        assert tools, f"{name}: transport answered MCP but exposed no tools"

    # The governance surface is functional, not merely registered: a read-only
    # call through the SAME transport Codex would spawn must answer.
    assert "config_show" in tools_by_server["loop-governance"], tools_by_server

    async def read_config():
        row = next(r for r in rows if r["name"] == "loop-governance")
        params = StdioServerParameters(
            command=row["command"], args=row["args"],
            env={**os.environ, **row["env"]}, cwd=None)
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), timeout=60)
                    return await asyncio.wait_for(session.call_tool("config_show", {}), timeout=60)

    result = asyncio.run(read_config())
    text = "".join(getattr(b, "text", "") for b in result.content
                   if getattr(b, "type", None) == "text")
    assert text.strip(), "loop-governance config_show returned no content"

