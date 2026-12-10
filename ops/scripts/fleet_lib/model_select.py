"""One model resolver for every agent (docs/plans/model-selection.md, phase 1).

(agent, tier, specialty, role) -> provider, model, effort. The catalog is
config/model-catalog.json; OpenRouter's lists stay in router-models.json.
Stdlib only and python 3.9: launchers run it without the fleet venv.
"""
from __future__ import annotations

import json
from pathlib import Path

from fleet_lib import models

TIERS = ("small", "medium", "high", "escalate")


class ModelSelectionError(RuntimeError):
    """The choice cannot be resolved; the message says why."""


def _find_catalog() -> Path:
    """config/model-catalog.json beside a deployed copy, else in the repo."""
    here = Path(__file__).resolve()
    deployed = here.parents[2] / "config" / "model-catalog.json"
    return deployed if deployed.is_file() else here.parents[3] / "config" / "model-catalog.json"


CATALOG_PATH = _find_catalog()
ROUTER_MODELS_PATH = Path(models._FLEET_ROUTER_MODELS)
MACHINE_PATH = Path.home() / ".steadfaste-fleet" / "models.json"


def _read(path: Path, optional: bool = False) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if optional:
            return {}
        raise ModelSelectionError(f"{path} does not exist")
    except (OSError, ValueError) as exc:
        raise ModelSelectionError(f"cannot read {path}: {exc}")
    if not isinstance(data, dict):
        raise ModelSelectionError(f"{path} must hold a JSON object")
    return data


def _section(data: dict, key: str, path: Path) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ModelSelectionError(f"{path}: '{key}' must be an object")
    return value


def provider_for(agent: str, role: str = "") -> tuple[str, str]:
    """(provider, where that choice came from).

    This machine's entry for the agent, this machine's default, the fleet's
    entry, then the fleet default. A role has its own entry and never follows
    the agent's provider.
    """
    catalog = _read(CATALOG_PATH)
    machine = _read(MACHINE_PATH, optional=True)
    group, name = ("roles", role) if role else ("agents", agent)
    fleet = _section(catalog, group, CATALOG_PATH)
    if role and role not in fleet:
        raise ModelSelectionError(f"unknown role '{role}' (known: {', '.join(fleet)})")
    local = _section(machine, group, MACHINE_PATH)
    if name in local:
        return str(local[name]), "this machine"
    if not role and machine.get("default"):
        return str(machine["default"]), "this machine"
    if name in fleet:
        return str(fleet[name]), "fleet role" if role else "fleet agent"
    return str(catalog.get("default") or ""), "fleet default"


def _bare(entry) -> str:
    return models._strip_routing_label(str(entry))[0]


def _pool(tiers: dict, tier: str, specialty: str) -> list:
    pools = tiers.get(tier) or {}
    return [m for m in (_bare(e) for e in pools.get(specialty) or pools.get("general") or []) if m]


def _router_effort(router: dict, model: str, tier: str) -> str:
    effort = router.get("effort") or {}
    if not effort.get("enabled"):
        return ""
    levels = (effort.get("models") or {}).get(model) or effort.get("levels") or []
    index = TIERS.index(tier)
    return str(levels[index]) if index < len(levels) else ""


def _pick(provider: str, model: str, effort: str, candidates: list, origin: str) -> dict:
    return {"provider": provider, "model": model, "effort": effort,
            "candidates": candidates, "origin": origin}


def resolve(agent: str, tier: str | None = None, specialty: str = "general",
            role: str = "") -> dict:
    """The model `agent` should use. Without a tier: the session-start pick."""
    if tier is not None and tier not in TIERS:
        raise ModelSelectionError(f"unknown tier '{tier}' (known: {', '.join(TIERS)})")
    provider, origin = provider_for(agent, role)
    providers = _section(_read(CATALOG_PATH), "providers", CATALOG_PATH)
    if provider not in providers:
        raise ModelSelectionError(
            f"unknown provider '{provider}' (known: {', '.join(providers)})")
    entry = providers[provider]

    if role:
        if provider != "openrouter":
            raise ModelSelectionError(
                f"the {role} role cannot use '{provider}' yet; only openrouter")
        model = _bare(models.get_reviewer_model())
        return _pick(provider, model, "", [model], origin)

    if entry.get("source") != "router-models.json":
        wanted = tier or "medium"
        pool = _pool(entry.get("tiers") or {}, wanted, specialty)
        if not pool:
            raise ModelSelectionError(
                f"no models listed for {provider} tier '{wanted}' in {CATALOG_PATH}")
        effort = str((entry.get("effort") or {}).get(wanted) or "")
        return _pick(provider, pool[0], effort, pool, origin)

    router = _read(ROUTER_MODELS_PATH)
    if tier is None:
        target = models.resolve_session_target(router_models=router)
        if not target["model"]:
            raise ModelSelectionError(f"no models: no session model in {ROUTER_MODELS_PATH}")
        model, label, _ = models._strip_routing_label(target["model"])
        return _pick(label or target["provider"] or provider, model, "", [model], origin)
    source = (entry.get("tier_map") or {}).get(tier, tier)
    pool = _pool(router.get("tiers") or {}, source, specialty)
    if not pool:
        raise ModelSelectionError(
            f"no models in {ROUTER_MODELS_PATH} for tier '{source}'")
    head = (router.get("tiers") or {}).get(source) or {}
    label = models._strip_routing_label(
        str((head.get(specialty) or head.get("general"))[0]))[1]
    return _pick(label or provider, pool[0], _router_effort(router, pool[0], tier), pool, origin)
