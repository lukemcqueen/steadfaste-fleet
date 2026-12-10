"""`fleet model` — choose which provider each coding agent uses (phase 2 of
docs/plans/model-selection.md). Stdlib only; reads through fleet_lib.model_select.

  fleet model status
  fleet model explain --agent codex [--tier high] [--specialty coding]
  fleet model use <provider> [--agent X | --role reviewer] [--fleet]
  fleet model reset [--agent X | --role reviewer]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from fleet_lib import envfile
from fleet_lib import model_select as ms

NOT_APPLIED = ("Recorded. No agent applies it yet: the agent adapters are phase 3 of "
               "docs/plans/model-selection.md, so sessions and launchers are unchanged.")


def _repo() -> Path:
    here = Path(__file__).resolve().parents[3]
    return here if (here / "ops" / "install").is_dir() else Path.home() / "steadfaste-fleet"


# --fleet edits the repo's catalog, never a deployed copy (fleet-update owns that).
FLEET_CATALOG_PATH = _repo() / "config" / "model-catalog.json"


def _key_value(name: str) -> str:
    return envfile.env_value(name)


def _known_agents() -> set:
    """Agent names from the harness registry; empty when it is not on this host."""
    try:
        text = (_repo() / "ops" / "install" / "harnesses" / "registry.yaml").read_text()
    except OSError:
        return set()
    return set(re.findall(r"^  - name: (\S+)", text, re.M))


def _check_agent(agent: str) -> None:
    known = _known_agents()
    if known and agent not in known:
        raise ms.ModelSelectionError(
            f"unknown agent '{agent}' (known: {', '.join(sorted(known))})")


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _check_choice(provider: str, agent: str, role: str) -> None:
    """Refuse, with the reason, a choice that could not work."""
    catalog = ms._read(ms.CATALOG_PATH)
    providers = ms._section(catalog, "providers", ms.CATALOG_PATH)
    if provider not in providers:
        raise ms.ModelSelectionError(
            f"unknown provider '{provider}' (known: {', '.join(providers)})")
    if agent and role:
        raise ms.ModelSelectionError("give --agent or --role, not both")
    if agent:
        _check_agent(agent)
    if role:
        if role not in ms._section(catalog, "roles", ms.CATALOG_PATH):
            raise ms.ModelSelectionError(f"unknown role '{role}'")
        if provider != "openrouter":
            raise ms.ModelSelectionError(f"the {role} role can only use openrouter yet")
    entry = providers[provider]
    if not entry.get("source") and not (entry.get("tiers") or {}).get("medium"):
        raise ms.ModelSelectionError(
            f"no models listed for {provider}; add its tiers to config/model-catalog.json first")
    key = entry.get("key")
    if key and agent not in entry.get("native_agents", []) and not _key_value(key):
        who = agent or "every agent"
        raise ms.ModelSelectionError(f"{provider} for {who} needs {key} in the fleet .env")


def _use(args) -> None:
    _check_choice(args.provider, args.agent, args.role)
    path = FLEET_CATALOG_PATH if args.fleet else ms.MACHINE_PATH
    data = ms._read(path, optional=not args.fleet)
    if args.role:
        data.setdefault("roles", {})[args.role] = args.provider
    elif args.agent:
        data.setdefault("agents", {})[args.agent] = args.provider
    else:
        data["default"] = args.provider
    _write(path, data)
    who = f"the {args.role} role" if args.role else args.agent or "agents by default"
    where = "the fleet" if args.fleet else "this machine"
    print(f"{who} -> {args.provider} on {where} ({path})")
    if not args.agent and not args.role:
        for name, own in sorted((data.get("agents") or {}).items()):
            print(f"  {name} has its own entry and stays on {own}")
    if args.fleet:
        print("Commit config/model-catalog.json; hosts get it with their next fleet-update.")
    print(NOT_APPLIED)


def _reset(args) -> None:
    data = ms._read(ms.MACHINE_PATH, optional=True)
    if args.role:
        removed = (data.get("roles") or {}).pop(args.role, None)
    elif args.agent:
        removed = (data.get("agents") or {}).pop(args.agent, None)
    else:
        removed = data.pop("default", None)
    if removed is None:
        print("Nothing to reset on this machine.")
        return
    _write(ms.MACHINE_PATH, data)
    print(f"Removed this machine's choice of {removed}.")


def _row(name: str, agent: str, role: str = "") -> None:
    try:
        pick = ms.resolve(agent, role=role)
        print(f"{name:<18} {pick['provider']:<11} {pick['model']:<36} {pick['origin']}")
    except ms.ModelSelectionError as exc:
        print(f"{name:<18} unavailable: {exc}")


def _status(args) -> None:
    catalog = ms._read(ms.CATALOG_PATH)
    machine = ms._read(ms.MACHINE_PATH, optional=True)
    agents = (_known_agents() | set(catalog.get("agents") or {})
              | set(machine.get("agents") or {}))
    print(f"{'agent':<18} {'provider':<11} {'session model':<36} chosen by")
    for agent in sorted(agents):
        _row(agent, agent)
    for role in sorted(catalog.get("roles") or {}):
        _row(f"role:{role}", "", role)


def _explain(args) -> None:
    _check_agent(args.agent)
    pick = ms.resolve(args.agent, tier=args.tier, specialty=args.specialty)
    print(f"agent      {args.agent}")
    print(f"provider   {pick['provider']}  (chosen by: {pick['origin']})")
    print(f"tier       {args.tier or 'session start'}  ({args.specialty})")
    print(f"model      {pick['model']}")
    print(f"effort     {pick['effort'] or 'not set'}")
    print(f"candidates {', '.join(pick['candidates'])}")


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="fleet model", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="verb", required=True)
    sub.add_parser("status").set_defaults(run=_status)
    explain = sub.add_parser("explain")
    explain.add_argument("--agent", required=True)
    explain.add_argument("--tier", choices=ms.TIERS)
    explain.add_argument("--specialty", default="general")
    explain.set_defaults(run=_explain)
    use = sub.add_parser("use")
    use.add_argument("provider")
    use.add_argument("--fleet", action="store_true", help="change the repo default")
    use.set_defaults(run=_use)
    reset = sub.add_parser("reset")
    reset.set_defaults(run=_reset)
    for command in (use, reset):
        command.add_argument("--agent", default="")
        command.add_argument("--role", default="")
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except ms.ModelSelectionError as exc:
        print(f"fleet model: {exc}", file=sys.stderr)
        return 1
    return 0
