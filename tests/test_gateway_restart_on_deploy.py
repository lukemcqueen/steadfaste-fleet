"""Deploying gateway CODE restarts the running gateways (deploy ≠ load).

Found 2026-12-09 (cycle 12353): cycle 12331's lock fix was deployed, yet both
gateways kept running the code they had loaded the day before, because only the
macOS plist carried a restart hook (and Linux none at all). Every file the
gateway process loads must now be registered with restart_running_fleet_gateways.

The set is DERIVED from ops/scripts/fleet_gateway/daemon.py's import graph
(static, via ast, including imports inside functions), so a module added later
without the hook fails here. Static only: nothing is executed or restarted.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
SCRIPTS = _REPO / "ops" / "scripts"
PKG = SCRIPTS / "fleet_gateway"
FLEET_UPDATE = _REPO / "ops" / "scripts" / "fleet-update.sh"
HOOK = "restart_running_fleet_gateways"
# Loaded by path, not by import: bot_locks._connect reads the bus core from
# ~/.steadfaste-fleet/queue.py (deployed from core/fleet_bus/queue.py).
LOADED_BY_PATH = {"core/fleet_bus/queue.py"}


def _resolve(module: str, level: int, here: Path) -> list[Path]:
    """Repo files a module name refers to (top-level scripts, the package, fleet_lib)."""
    if level:                                    # relative: within fleet_gateway
        base = PKG
        parts = module.split(".") if module else []
    else:
        parts = module.split(".")
        if parts[0] == "fleet_gateway":
            base, parts = PKG, parts[1:]
        elif parts[0] == "fleet_lib":
            base, parts = SCRIPTS / "fleet_lib", parts[1:]
        else:
            base = SCRIPTS
    cand = base.joinpath(*parts) if parts else base
    out = []
    if cand.with_suffix(".py").is_file():
        out.append(cand.with_suffix(".py"))
    elif (cand / "__init__.py").is_file():
        out.append(cand / "__init__.py")
    return out


def runtime_files() -> set[str]:
    seen, todo = set(), [PKG / "daemon.py", PKG / "__init__.py"]
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        for node in ast.walk(ast.parse(f.read_text())):
            targets = []
            if isinstance(node, ast.Import):
                for a in node.names:
                    targets += _resolve(a.name, 0, f)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                targets += _resolve(mod, node.level, f)
                for a in node.names:            # `from . import usage`, `from fleet_lib import models`
                    sub = f"{mod}.{a.name}" if mod else a.name
                    targets += _resolve(sub, node.level, f)
            todo += [t for t in targets if t not in seen]
    rel = {str(p.relative_to(_REPO)) for p in seen}
    return rel | LOADED_BY_PATH


def _registers() -> dict[str, str]:
    out = {}
    for line in FLEET_UPDATE.read_text().splitlines():
        m = re.match(r'\s*register(?:_orch)?\s+"([^"]+)"\s+"[^"]+"(?:\s+"([^"]*)"\s+"([^"]*)")?', line)
        if m:
            out.setdefault(m.group(1), m.group(3) or "")
    return out


def test_the_import_graph_is_what_we_think_it_is():
    files = runtime_files()
    for must in ("ops/scripts/fleet_gateway/daemon.py", "ops/scripts/bot_locks.py",
                 "ops/scripts/gateway_envelope.py", "ops/scripts/fleet_gateway/usage.py",
                 "ops/scripts/fleet_lib/models.py", "core/fleet_bus/queue.py"):
        assert must in files, must
    # subprocess adapters and one-shot tools are not loaded by the daemon
    assert "ops/scripts/fleet_gateway/claude_control.py" not in files
    assert "ops/scripts/fleet_gateway/config_repair.py" not in files


def test_every_file_the_gateway_loads_restarts_it_when_deployed():
    regs = _registers()
    missing = sorted(f for f in runtime_files() if f in regs and regs[f] not in
                     (HOOK, "restart_fleet_gateway"))
    assert not missing, f"gateway code deployed without a restart hook: {missing}"
    unregistered = sorted(f for f in runtime_files() if f not in regs)
    assert not unregistered, f"gateway code never deployed: {unregistered}"


def _fn(name: str) -> str:
    src = FLEET_UPDATE.read_text()
    body = src[src.index(f"{name}() {{"):]
    return body[:body.index("\n}\n")]


def test_the_code_hook_restarts_only_running_gateways_on_both_runners():
    body = _fn(HOOK)
    assert "--restart-loaded" in body                         # per-agent: loaded only
    assert "local label=com.fleet.fleet-gateway" in body
    assert 'launchctl list "$label"' in body                  # macOS: only when loaded
    assert "kickstart -k" in body
    assert "is-active --quiet fleet-gateway.service" in body  # Linux: only when active
    assert "systemctl --user restart fleet-gateway.service" in body
    assert "launchctl load" not in body and "enable" not in body   # never re-enables a paused one


def test_the_hook_is_dispatched_and_never_doubles_the_plist_restart():
    src = FLEET_UPDATE.read_text()
    disp = src[src.index("restart_fleet_gateway) restart_fleet_gateway ;;"):]
    disp = disp[:disp.index("esac\n    done")]
    assert f"{HOOK})" in disp and "*\" restart_fleet_gateway \"*) continue" in disp


def test_fleet_update_still_parses():
    r = subprocess.run(["bash", "-n", str(FLEET_UPDATE)], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
