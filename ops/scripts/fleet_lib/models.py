#!/usr/bin/env python3
"""
fleet_lib/models.py — Shared model configuration loader (canonical, Hermes-independent).

Canonical home of the model-config logic in hermes_models.py, moved so no fleet
component requires the Hermes runtime to resolve it (component-hermes-separation
S1c). `hermes_models` remains as a thin re-export shim.

All Ollama model names used across the project are configured in
~/steadfaste-fleet/.env (preferred) or ~/.hermes/models.env (legacy fallback),
which survive fleet-update.sh (they're outside the repo).
This module provides a single importable function that every script uses,
replacing scattered hardcoded constants with a unified lookup.

Resolution priority (highest to lowest):
  1. Runtime environment variable (os.environ) — for one-off overrides
  2. ~/steadfaste-fleet/.env — unified config file (new, preferred)
  3. ~/.hermes/models.env — legacy model-only config (fallback)
  4. Hardcoded default — shipped with the repo, always the last fallback

Defined env vars (see ~/steadfaste-fleet/.env for current values):
  JUDGE_MODEL       — LLM-as-judge scorer (default: qwen2.5:3b)
  EMBEDDING_MODEL   — Text embeddings (default: nomic-embed-text)
  CODING_MODEL      — Code generation via offline_code (default: auto-detected)
  CREATIVE_MODEL    — Creative/text generation (consumer: agent-daily-bible-reading.py,
                      which reads it with get_model() and guards it with qualify_model())

Usage:
    from fleet_lib.models import get_model
    from hermes_models import get_model  # back-compat shim

    judge = get_model("JUDGE_MODEL", "qwen2.5:3b")
    embed = get_model("EMBEDDING_MODEL", "nomic-embed-text:v1.5")
"""

from __future__ import annotations  # PEP 604 unions (dict[str,str] | None) in annotations
                                     # are lazy strings under 3.10+; under the fleet-gateway
                                     # daemon's interpreter (system /usr/bin/python3 = 3.9 on
                                     # macOS) the future import is REQUIRED or the def line
                                     # raises TypeError at import time (measured 2026-11-30,
                                     # cycle gateway-model-39-fix: the gateway's lazy
                                     # fleet_lib import died on resolve_session_target's
                                     # signature and the fleet model default fell back empty).

import os
import sys
import time

_HERMES_FLEET_ENV = os.path.expanduser("~/steadfaste-fleet/.env")
_LEGACY_MODELS_ENV = os.path.expanduser("~/.hermes/models.env")
_CACHE = None


def _load_env_file(path: str) -> dict[str, str]:
    """Load KEY=value pairs from a simple env file (no ``export`` keyword)."""
    result: dict[str, str] = {}
    if not os.path.isfile(path):
        return result
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, _, val = line.partition("=")
                    result[key.strip()] = val.strip().strip("'\"").strip()
    except (OSError, IOError) as exc:
        # The file's ABSENCE is a supported state (handled above); a present-but-unreadable
        # file is a real problem that would otherwise show up as "every model silently
        # reverted to its default" — say so rather than returning an empty config.
        print(f"WARNING: cannot read {path}: {exc}", file=sys.stderr)
    return result


def load_models_env() -> dict[str, str]:
    """Load model env vars from ~/steadfaste-fleet/.env (preferred),
    falling back to ~/.hermes/models.env (legacy).

    Returns a dict of KEY=value pairs.  Results are cached after first read.
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE

    # Try the new unified file first, then the legacy file
    result = _load_env_file(_HERMES_FLEET_ENV)
    if not result:
        result = _load_env_file(_LEGACY_MODELS_ENV)

    _CACHE = result
    return _CACHE


def get_model(env_var: str, default: str) -> str:
    """Resolve a model name from env var → env files → default.

    Args:
        env_var: Name of the environment variable (e.g. "JUDGE_MODEL").
        default: Hardcoded fallback shipped with the repo.

    Returns:
        The resolved model name string.
    """
    models_env = load_models_env()
    return models_env.get(env_var) or os.environ.get(env_var) or default


# ── Canonical adversarial reviewer (DRY, 2026-11-13, cycle 8265) ────────────
# ONE source of truth for the reviewer model. The Close-gate (loop-gov-mcp),
# plan reviewer (adversarial-review.py), deepseek-review-mcp and the pi agent
# backend all resolve their default here; changing the reviewer is an edit HERE,
# not 5 files. The env var ADVERSARIAL_REVIEWER_MODEL is honored first everywhere.
#
# ROUTED default (2026-11-30, Luke: "For adversarial, I don't like that it's
# pinned. Please use the same process to find the cheapest relevant pro model for
# reviews."): the reviewer default is now resolved the way the daily brief cron
# routes its delivery — `jev route` classifies the review task (tier +
# specialty), config/router-models.json's pool for that pair is the candidate
# set, and the cheapest non-flash PRO member is the pick. The 2026-10-18
# directive (FLASH SHOULD NOT BE THE REVIEWER DEFAULT) is enforced IN CODE by
# the pool walk (flash-class members are skipped using the config's
# free_tier_policy.class token), never by pool-order luck. Fail-closed: any
# routing failure (jev missing, pool missing, parse error) resolves to
# REVIEWER_MODEL_DEFAULT — the constant below is the canonical safety net, so a
# gate that loses its router still judges with the known-good measured model
# (measured 2026-11-26 at production prompt size — record: cycle 15202
# `reviewer-model-repoint-and-stale-docs`, commits f57516e3: perfect recall
# 12/12 + 5/5 on a planted-defect battery, p50 8.6s / max 9.6s; the repoint TO
# this id is that cycle's own close) rather than silently
# switching to a different, unmeasured judge.
REVIEWER_MODEL_DEFAULT = "deepseek/deepseek-v4-pro"

# The standing prompt for the reviewer's `jev route` classification — the same
# process the daily brief cron uses, with the REVIEW task as the prompt. Measured
# 2026-11-30 — record: docs/evidence/reviewer-route-ab-2026-11-30/README.md
# (cycle 15324): routes hard/coding -> the hard/coding pool head (openai/gpt-6-luna),
# which returned verdicts comparable to the pinned constant's on the screen
# materials, never produced MORE findings than the constant on any real-blob run,
# and is several-fold cheaper — the derivation lives in that README. The
# pick also accepts the gate's effort=none operating point.
REVIEWER_ROUTING_PROMPT = (
    "Adversarially review a governance change: verify the diff's claims against "
    "committed evidence, catch planted defects (fabrication, unverified-claim, "
    "injection) in a change to enforcement code, and return a CLEAN/FINDINGS "
    "verdict with findings JSON."
)

_REVIEWER_ROUTE_TIMEOUT_S = 20.0
_REVIEWER_ROUTE_TTL_S = 300.0
_REVIEWER_ROUTE_CACHE: dict = {"at": 0.0, "model": ""}


def _run_jev_route(prompt: str, current: str) -> dict:
    """One `jev route` call. Returns the parsed JSON dict, or {} on ANY failure
    (binary missing, non-zero exit, non-JSON output) — routing never raises, but
    every failure reason is reported on stderr so a silent fallback to the
    constant is never mistaken for a successful route."""
    import json
    import subprocess

    try:
        proc = subprocess.run(
            ["jev", "route", "--prompt", prompt, "--current", current],
            capture_output=True, text=True, timeout=_REVIEWER_ROUTE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"WARNING: reviewer routing: cannot run `jev route` "
              f"({type(exc).__name__}: {exc}); failing closed to "
              f"REVIEWER_MODEL_DEFAULT", file=sys.stderr)
        return {}
    if proc.returncode != 0:
        print(f"WARNING: reviewer routing: `jev route` exited {proc.returncode} "
              f"({(getattr(proc, 'stderr', '') or '').strip()[:200]}); failing "
              f"closed to REVIEWER_MODEL_DEFAULT", file=sys.stderr)
        return {}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        print(f"WARNING: reviewer routing: `jev route` returned non-JSON "
              f"({exc}); failing closed to REVIEWER_MODEL_DEFAULT", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(f"WARNING: reviewer routing: `jev route` returned "
              f"{type(data).__name__}, not an object; failing closed to "
              f"REVIEWER_MODEL_DEFAULT", file=sys.stderr)
        return {}
    return data


def _reviewer_pool(tier: str, specialty: str, router_models_path: str = "") -> list:
    """The candidate pool for a routed (tier, specialty): tiers[tier][specialty],
    falling back to tiers[tier][general]. Empty when the config or tier is missing."""
    import json

    path = router_models_path or _FLEET_ROUTER_MODELS
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return []
    tiers = doc.get("tiers") or {}
    specs = tiers.get(tier) or {}
    return list(specs.get(specialty) or specs.get("general") or [])


def _flash_class_token(router_models_path: str = "") -> str:
    """The class token marking a banned cheap judge, from free_tier_policy.class."""
    import json

    path = router_models_path or _FLEET_ROUTER_MODELS
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return "flash"
    return str((doc.get("free_tier_policy") or {}).get("class") or "flash").lower()


def route_reviewer_model(router_models_path: str = "") -> str:
    """Route the reviewer via `jev route` + the fleet pool walk (the cron's process).

    Returns the BARE `provider/model` id (the `openrouter:` label stripped — the
    API consumes the bare id), or '' when routing cannot answer. The caller falls
    back to REVIEWER_MODEL_DEFAULT: a gate that loses its router must still judge
    with the known-good constant, never silently a different unmeasured model.

    Flash-class members are skipped IN CODE using the config's
    free_tier_policy.class token (2026-10-18: FLASH SHOULD NOT BE THE REVIEWER
    DEFAULT), so the ban holds even if pool order changes. Cached with a TTL so
    one close window uses ONE stable judge without spawning `jev` per blob.
    """
    now = time.monotonic()
    cached = _REVIEWER_ROUTE_CACHE.get("model", "")
    if cached and now - _REVIEWER_ROUTE_CACHE.get("at", 0.0) < _REVIEWER_ROUTE_TTL_S:
        return cached
    current = os.environ.get("ADVERSARIAL_REVIEWER_MODEL") \
        or load_models_env().get("ADVERSARIAL_REVIEWER_MODEL") \
        or REVIEWER_MODEL_DEFAULT
    data = _run_jev_route(REVIEWER_ROUTING_PROMPT, "openrouter:" + current)
    if not isinstance(data, dict):
        data = {}
    tier = str(data.get("tier") or "")
    specialty = str(data.get("specialty") or "")
    if not tier or not specialty:
        # An EMPTY dict was already reported by _run_jev_route; a non-empty one
        # missing the keys is a distinct, otherwise-silent failure mode.
        if data:
            print(f"WARNING: reviewer routing: `jev route` gave no tier/specialty "
                  f"(keys: {sorted(data)}); failing closed to "
                  f"REVIEWER_MODEL_DEFAULT", file=sys.stderr)
        return ""
    banned = _flash_class_token(router_models_path)
    for entry in _reviewer_pool(tier, specialty, router_models_path):
        bare, _, _ = _strip_routing_label(str(entry))
        if not bare:
            continue
        if banned and banned in bare.lower():
            continue
        _REVIEWER_ROUTE_CACHE.update(at=now, model=bare)
        return bare
    print(f"WARNING: reviewer routing: no non-flash member in the {tier}/"
          f"{specialty} pool; failing closed to REVIEWER_MODEL_DEFAULT",
          file=sys.stderr)
    return ""


def _clear_reviewer_route_cache() -> None:
    """Clear the routed-reviewer cache (for tests)."""
    _REVIEWER_ROUTE_CACHE.update(at=0.0, model="")


def get_reviewer_default() -> str:
    """The canonical reviewer default WITHOUT the per-host env override: routed,
    else REVIEWER_MODEL_DEFAULT. The light tier resolves through this so a host's
    ADVERSARIAL_REVIEWER_MODEL override never leaks into the light judge
    (documented .env.example distinction)."""
    return route_reviewer_model() or REVIEWER_MODEL_DEFAULT


def get_reviewer_model() -> str:
    """Resolve the reviewer default: env ADVERSARIAL_REVIEWER_MODEL, else the
    routed default (never flash), else the canonical constant (fail-closed).

    Reads process env FIRST, then the env file, then routes, then the canonical
    constant — matching the reviewer surfaces' own `_env_value` semantics (a
    host's process-level override must win, exactly as loop-gov reads it), and
    differing from the generic get_model() order on purpose.
    """
    filename = os.environ.get("ADVERSARIAL_REVIEWER_MODEL") \
        or load_models_env().get("ADVERSARIAL_REVIEWER_MODEL")
    if filename:
        return filename
    return get_reviewer_default()


def qualify_model(value: str, default: str, *, endpoint: str = "") -> str:
    """Guard a model id that an HTTP endpoint addresses as ``provider/model``.

    CREATIVE_MODEL is the fleet's *creative* text path and its consumer reaches a remote
    OpenAI-compatible endpoint (agent-daily-bible-reading.py). Its value lives in a
    per-host ``~/steadfaste-fleet/.env``, so a host may carry a *bare* Ollama-style id
    (``deepseek-v4-flash``) that the endpoint cannot resolve. Rather than send an
    unusable id upstream and fail the run, fall back to ``default`` and say so on
    stderr — a silent substitution would hide a real config mistake.

    Callers read the contract with ``get_model()`` (the form the fleet's consumer scan
    recognises) and hand the resolved value here.

    Args:
        value: The resolved model id.
        default: Provider-qualified fallback (e.g. "deepseek/deepseek-chat").
        endpoint: Endpoint the id will be sent to (for the warning only).

    Returns:
        A provider-qualified model id.
    """
    if "/" in value:
        return value
    print(
        f"WARNING: {value!r} is not a provider-qualified model id "
        f"(expected 'provider/model'); using {default!r}"
        + (f" against {endpoint}" if endpoint else ""),
        file=sys.stderr,
    )
    return default


def _clear_cache() -> None:
    """Clear the cached steadfaste-fleet.env contents (for testing)."""
    global _CACHE
    _CACHE = None


# ── Fleet-owned session/cron model resolvers (decouple-fleet-model-materializer,
#    cycle 8566) ──────────────────────────────────────────────────────────────
# steadfaste-fleet is the SINGLE authority for the session/cron model; Hermes
# config.yaml is a MATERIALIZED artifact, not the source. The derive-and-decide
# logic lives ONLY here in Python (reviewer ADV-0-2) so it is directly testable;
# the shell materializer (materialize-fleet-model.sh) is a thin caller.
#
# Source priority (highest -> lowest):
#   1. process env / env-dict (SESSION_MODEL / SESSION_PROVIDER)   — one-off override
#   2. ~/steadfaste-fleet/.env                                      — per-host override
#   3. config/router-models.json `baseline`                        — fleet canonical
# The baseline is a routing-labelled `<provider>:<provider>/<model>` id; the
# resolver STRIPS the label prefix to the bare `provider/model` that hermes
# config.yaml must hold (a label 400s every turn).

_FLEET_ROUTER_MODELS = os.path.expanduser("~/steadfaste-fleet/config/router-models.json")


def _router_models_baseline(router_models_path: str = "") -> str:
    """Return the `baseline` field of the fleet router-models.json, or '' if absent."""
    path = router_models_path or _FLEET_ROUTER_MODELS
    try:
        with open(path) as f:
            import json
            doc = json.load(f)
            return str(doc.get("baseline") or "")
    except (OSError, ValueError):
        return ""


def _strip_routing_label(value: str) -> tuple[str, str, bool]:
    """Split a routing-labelled `<label>:<org>/<model>` id into (model, provider, had_label).

    A routing label is `label:org/model` — a colon AND a slash AFTER it
    (hermes-model-config: an Ollama tag like `qwen2.5:3b` has a colon but no slash
    after it, and is NOT a routing label). Returns the bare `org/model` id as
    `model`, the `label` as `provider` (the fleet convention: the label names the
    provider/key), and whether a label was present.
    """
    if ":" in value and "/" in value.split(":", 1)[1]:
        label, _, model = value.partition(":")
        return model, label, True
    return value, "", False


def resolve_session_target(source_env: dict[str, str] | None = None,
                           router_models: dict | None = None) -> dict:
    """Resolve the canonical session model target (model, provider) from fleet sources.

    Pure derive step — the idempotence decision and validation live here so they are
    testable independent of Hermes. Returns a dict with keys:
      model, provider, has_label, source
    where `source` is one of "env", "envfile", "baseline".
    """
    src_env = dict(source_env or os.environ)
    model = src_env.get("SESSION_MODEL", "") or load_models_env().get("SESSION_MODEL", "")
    provider = src_env.get("SESSION_PROVIDER", "") or load_models_env().get("SESSION_PROVIDER", "")
    if model:
        return {"model": model, "provider": provider,
                "has_label": _is_label_pattern(model), "source": "env"}
    # fall back to the router-models.json baseline (fleet canonical), label-stripped
    baseline = ""
    if router_models and isinstance(router_models, dict):
        baseline = str(router_models.get("baseline") or "")
    if not baseline:
        baseline = _router_models_baseline()
    bare, implied_provider, _ = _strip_routing_label(baseline)
    return {"model": bare, "provider": provider or implied_provider,
            "has_label": _is_label_pattern(bare), "source": "baseline"}


def _is_label_pattern(value: str) -> bool:
    """True when `value` still carries a routing label (`label:org/model`).

    The fleet baseline is legitimately routing-labelled (`openrouter:org/model`);
    after `_strip_routing_label` the bare id must be clean. This check catches a
    DOUBLE label (openrouter:nous:deepseek/x) or a leaked label that would 400
    every turn if written into model.default. An Ollama tag (`qwen2.5:3b`) has a
    colon but no slash after it, and is not a routing label.
    """
    return ":" in value and "/" in value.split(":", 1)[1]


def session_change_decision(current_model: str, target: dict) -> bool:
    """Idempotence check: True only when the materializer must write model.default.

    A routing label on the target is a RED state that must never be written (a label
    in model.default 400s every turn) — but the decision here is about WRITE-versus-noop,
    so a labelled target counts as "change" (the caller then fails closed rather than
    writing). The bare-id VALIDATION is the caller's job (fail loudly, do not write).
    """
    return current_model != target["model"] or target["has_label"] is True


def get_session_model() -> dict:
    """Return the resolved session model target as a dict (callers read .model/.provider)."""
    return resolve_session_target()


def get_cron_model() -> str:
    """Resolve the fleet cron model id (primary): SESSION or CRON env -> baseline."""
    env = dict(os.environ)
    for k in ("CRON_MODEL", "SESSION_MODEL"):
        v = env.get(k, "") or load_models_env().get(k, "")
        if v:
            return v
    return get_session_model()["model"]
