#!/usr/bin/env python3
"""The ONE reader of the fleet-owned MCP manifest (plan addendum M1/M2, cycle 11920).

<deploy>/mcp/servers.json is written by mcp-surface.inc.sh `mcp_surface_manifest` on
every fleet-update.sh write run and every `fleet install`. It describes the DEPLOYED
surface: {"mcpServers": {name: {"command": <abs python>, "args": [<abs script>, ...]}},
"unresolved": [names]} — command + args only, no env. It is NOT a drop-in harness
config: the pi, opencode and codex adapters add env AGENT_NAME per server, so a harness
reading it directly gets no AGENT_NAME (FU-4); wire harnesses with `fleet install <h>`.

Consumers: `fleet mcp list|verify` (fleet.py) and the doctor's manifest check. Both
read files only: no lock, no network, no MCP handshake — existence checks only, so
verify answers while the deploy mutex is held.

Repo: ops/scripts/fleet/mcp_manifest.py — deployed: <deploy>/scripts/mcp_manifest.py.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def deploy_dir() -> Path:
    """The deploy dir — the same default paths.inc.sh's fleet_deploy_dir uses."""
    return Path(os.environ.get("FLEET_DEPLOY_HOME") or (Path.home() / ".steadfaste-fleet"))


def manifest_path(deploy: Path | None = None) -> Path:
    return (deploy or deploy_dir()) / "mcp" / "servers.json"


def deployed(deploy: Path | None = None) -> bool:
    """A deploy has happened iff the deploy sentinel fleet-update.sh writes exists."""
    return ((deploy or deploy_dir()) / ".steadfaste-deploy").is_file()


class ManifestError(Exception):
    pass


def read(deploy: Path | None = None) -> dict:
    """The parsed manifest. Raises ManifestError when missing or malformed."""
    p = manifest_path(deploy)
    try:
        doc = json.loads(p.read_text())
    except FileNotFoundError:
        raise ManifestError(f"{p} is missing") from None
    except (OSError, ValueError) as e:
        raise ManifestError(f"{p} cannot be read ({type(e).__name__}: {e})") from None
    if (not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict)
            or not isinstance(doc.get("unresolved", []), list)):
        raise ManifestError(f"{p} does not have the manifest shape")
    return doc


def rows(doc: dict) -> list:
    """[(name, command, script, extra_args, resolves)] for every listed server, then
    (name, "", "", [], False) for every unresolved one."""
    out = []
    for name, entry in doc["mcpServers"].items():
        entry = entry if isinstance(entry, dict) else {}
        command = str(entry.get("command") or "")
        args = entry.get("args") if isinstance(entry.get("args"), list) else []
        script = str(args[0]) if args else ""
        out.append((name, command, script, [str(a) for a in args[1:]],
                    bool(script) and Path(script).is_file()))
    for name in doc.get("unresolved", []):
        out.append((str(name), "", "", [], False))
    return out


def verify(deploy: Path | None = None) -> tuple[bool, list]:
    """(ok, problems). Not ok when the manifest is missing or malformed, a listed script
    is missing, a server's python is not executable, or "unresolved" is non-empty — a
    surface server that cannot be wired is a failure, not a warning."""
    try:
        doc = read(deploy)
    except ManifestError as e:
        return False, [str(e)]
    problems = []
    for name, command, script, _extra, resolves in rows(doc):
        if name in doc.get("unresolved", []) and not command:
            problems.append(f"{name}: unresolved — its script was not found at deploy time")
            continue
        if not resolves:
            problems.append(f"{name}: script missing: {script or '(none)'}")
        if not (command and os.path.isfile(command) and os.access(command, os.X_OK)):
            problems.append(f"{name}: python not executable: {command or '(none)'}")
    return not problems, problems
