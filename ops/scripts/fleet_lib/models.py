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


# ── Canonical adversarial reviewer (shared Python resolver) ─────────────────
# Close-gate heavy reviewer, plan reviewer, and deepseek-review-mcp resolve
# through this module. ADVERSARIAL_REVIEWER_MODEL is the intentional heavy-tier
# override. The optional Pi agent-backend shell script is separate and requires
# an explicit model value; it does not import this resolver.
#
# ROUTED default (2026-11-30, Luke: "For adversarial, I don't like that it's
# pinned. Please use the same process to find the cheapest relevant pro model for
# reviews."): `jev route` classifies the review prompt (tier + specialty), then
# this resolver walks the corresponding configured pool (or that tier's general
# pool) in order, skipping members of `free_tier_policy.class`. The first
# remaining member is selected; pool order is expected to place the cheapest
# relevant pro first, but the resolver itself does not calculate or sort prices.
# The 2026-10-18 directive (FLASH SHOULD NOT BE THE REVIEWER DEFAULT) is enforced
# by skipping flash-class members in code, never by pool-order luck. The light
# close tier calls get_reviewer_default() and intentionally ignores the heavy
# override.
# Fail-closed: routing failures (jev missing, pool missing, parse error) resolve
# to REVIEWER_MODEL_DEFAULT — the measured, known-good safety net below — rather
# than silently switching to an unverified judge.
# Quality measurement (cycle 15202, commits f57516e3): perfect recall 12/12 + 5/5
# on a planted-defect battery, p50 8.6s / max 9.6s.
# PINNED TO THE DATED SNAPSHOT (2026-12-02, cycle
# `reviewer-cost-ledger-and-fallback-pin`, from the titus worker proposal "pin
# reviewer model + review-cost capture"). Two reasons, both checkable in
# config/router-models.json:
#   1. The undated `deepseek/deepseek-v4-pro` alias has NO entry anywhere in that
#      file — not in `prices`, not in `rejected` — so the daily
#      orch-model-market-scan.py never prices it, and a close gate that falls
#      back to it lands in a judge nothing in the fleet costs.
#   2. The dated -0813 IS in the table: in $0.5808/M, out $1.7424/M, cache_read
#      $0.097/M (2026-12-01 scan; blended $2.3232/M, under the hard $3.00/M cap).
# NOTE for anyone reading the proposal: its "$0.111/M in, 8x cheaper input"
# figures are the 2026-11-27/28 captures, stale against the repo's own table. On
# the CURRENT rates the input advantage over the undated alias is ~1.5x and the
# OUTPUT rate is ~1.15x dearer — so this pin is a TRACKED-PRICE decision, not the
# 9x saving the proposal claims. The real saving stays routing: where a Jev key
# exists, `jev route` selects the cheapest routed pro (measured 2026-11-30:
# openai/gpt-6-luna at $0.05 in / $0.25 out), which is an operator-gated rollout.
REVIEWER_MODEL_DEFAULT = "deepseek/deepseek-v4-pro-0813"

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


def screen_reviewer_override(value: str, name: str) -> str:
    """A reviewer override as a bare model id, or '' when unset or banned.

    The flash ban covers every reviewer source: a banned override is ignored,
    said so on stderr, and reported by fleet-doctor.
    """
    model = _strip_routing_label((value or "").strip())[0]
    banned = _flash_class_token()
    if model and banned and banned in model.lower():
        print(f"WARNING: {name}={model} ignored: {banned}-class models may not "
              f"review; using the routed default", file=sys.stderr)
        return ""
    return model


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
    """Resolve the reviewer default: a permitted ADVERSARIAL_REVIEWER_MODEL, else the
    routed default (never flash), else the canonical constant (fail-closed).

    Reads process env FIRST, then the env file, then routes, then the canonical
    constant — matching the reviewer surfaces' own `_env_value` semantics (a
    host's process-level override must win, exactly as loop-gov reads it), and
    differing from the generic get_model() order on purpose.
    """
    override = os.environ.get("ADVERSARIAL_REVIEWER_MODEL") \
        or load_models_env().get("ADVERSARIAL_REVIEWER_MODEL")
    # Screening also strips a routing label (`openrouter:org/model`), which is
    # not an API model id.
    return screen_reviewer_override(
        override, "ADVERSARIAL_REVIEWER_MODEL") or get_reviewer_default()


def _review_price_rates(model: str, router_models_path: str = "") -> dict:
    """Per-MILLION rates for `model` from config/router-models.json, or {} if unpriced.

    Reads the fleet's OWN price table — the one `orch-model-market-scan.py`
    refreshes daily from the live catalog and `router-pools.py` applies under
    governance — instead of a hand-copied snapshot. Both the `prices` block
    (routed / priced candidates) and `rejected` (priced but no longer routed,
    which is where the fail-closed reviewer constant lives) carry rates, so the
    fallback judge is still costable. An absent model returns {} — the caller
    records NULL, never a fabricated 0.
    """
    import json

    path = router_models_path or _FLEET_ROUTER_MODELS
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    key = model if str(model).startswith("openrouter:") else "openrouter:" + str(model)
    entry = (doc.get("prices") or {}).get(key)
    if isinstance(entry, dict):
        rates = {"in": _rate(entry.get("in")), "out": _rate(entry.get("out")),
                 "cr": _rate(entry.get("cache_read"))}
        if rates["in"] is not None and rates["out"] is not None:
            return rates
        return {}
    rej = (doc.get("rejected") or {}).get(key)
    if isinstance(rej, dict):
        # `rejected` entries carry no cache rate; bill cache-read at the input
        # rate rather than dropping it (the split cannot flatter the estimate).
        in_rate = _rate(rej.get("in_usd_per_m"))
        out_rate = _rate(rej.get("out_usd_per_m"))
        if in_rate is None or out_rate is None:
            return {}
        return {"in": in_rate, "out": out_rate,
                "cr": _rate(rej.get("cache_read")) or in_rate}
    return {}


def _rate(value):
    """A usable USD-per-million rate: a finite, non-negative number, else None.

    A rate that is a string, a bool, NaN, infinite or negative is a broken price
    table, not a cheap model. Refusing it here makes the whole row record NULL
    rather than a price nobody can justify.
    """
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _price_table_rev(router_models_path: str = "") -> str:
    """Date of the newest `price_refresh_note_<date>` in the table, else 'unknown'."""
    import json

    path = router_models_path or _FLEET_ROUTER_MODELS
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return "unknown"
    notes = [k for k in (doc.get("derivation") or {})
             if k.startswith("price_refresh_note_")]
    return max(notes)[len("price_refresh_note_"):] if notes else "unknown"


def estimate_review_cost(model: str, usage: dict | None,
                         router_models_path: str = "") -> float | None:
    """Best-effort USD for ONE reviewer call, from the provider's own usage.

    Telemetry-only: never raises, and returns None (the ledger column stays
    NULL) whenever the cost cannot be established — unknown model, missing
    usage, or a malformed usage field. NEVER 0 for an unpriced model: a
    fabricated zero reads downstream as "this review was free".

    Reasoning tokens are billed at the output rate, and HOW they are counted depends
    on the shape the provider reported: this fleet's ledger records them DISJOINT
    from completion_tokens (measured on moses 2026-12-02: openai/gpt-6-luna 10,972
    completion vs 261,672 reasoning), but the OpenRouter default shape reports
    reasoning as a SUBSET of completion_tokens. Both shapes are handled — see
    `_billable_output` — so neither double-counts nor credits the bill.

    CONTRACT for consumers: when `review_price_snapshot` labels the row
    `out=enveloped(lower-bill-assumed)` the usage fitted BOTH accounting shapes,
    so the recorded USD is a LOWER BOUND on what was billed, not the bill. Any
    report that SUMS estimated_cost_usd must either exclude those rows
    (`WHERE price_snapshot NOT LIKE '%lower-bill-assumed%'`) or present the total
    as a floor. The label exists precisely so a total never silently converts a
    conservative assumption into a confident figure.
    """
    rates = _review_price_rates(model, router_models_path)
    if not rates or not usage:
        return None
    in_rate, out_rate = rates.get("in"), rates.get("out")
    if in_rate is None or out_rate is None:
        return None
    cr_rate = rates.get("cr")
    if cr_rate is None:
        cr_rate = in_rate
    prompt = _as_count(usage, "prompt_tokens", required=True)
    completion = _as_count(usage, "completion_tokens", required=True)
    cache_read = _as_count(_details(usage, "prompt_tokens_details"), "cache_read_tokens")
    reasoning = _as_count(_details(usage, "completion_tokens_details"), "reasoning_tokens")
    if (prompt is None or completion is None
            or cache_read is None or reasoning is None):
        return None
    cache_read = min(cache_read, prompt)
    miss = prompt - cache_read
    out_tokens, _shape = _billable_output(completion, reasoning)
    return round(miss * in_rate / 1e6
                 + cache_read * cr_rate / 1e6
                 + out_tokens * out_rate / 1e6, 6)


def _details(usage: dict, key: str) -> dict:
    """The nested detail dict, or {} when the provider omitted or malformed it."""
    val = usage.get(key)
    return val if isinstance(val, dict) else {}


def _as_count(usage: dict, field: str, required: bool = False):
    """A token count as an INT, or None when the value cannot be trusted.

    Deliberately strict: a float is refused rather than truncated (1.5 tokens is
    not a rounding question, it is a usage blob nobody produced), a bool is not
    a count, and a negative is malformed telemetry that would otherwise write a
    CREDIT into the fleet's bill. An ABSENT optional field is 0 — providers
    legitimately omit cache and reasoning details. An absent REQUIRED field
    (prompt / completion) is None: without it the row cannot be priced, and
    treating it as 0 would report a free review.
    """
    if field not in usage:
        return None if required else 0
    value = usage.get(field)
    if value is None:
        return None if required else 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _billable_output(completion: int, reasoning: int):
    """(billable output tokens, shape label) for a provider usage pair.

    Two shapes are in the wild and they are indistinguishable by field name:
      * DISJOINT — reasoning_tokens reported SEPARATELY from completion_tokens.
        This host's ledger shows it (gpt-6-luna 10,972 completion / 261,672
        reasoning): reasoning alone can exceed completion, which a subset shape
        cannot produce. Bill the SUM.
      * SUBSET — reasoning_tokens is a detail of completion_tokens (the
        OpenRouter default envelope). Bill completion_tokens ONCE; adding
        reasoning here would double-charge the thinking.

    `reasoning > completion` is impossible under the subset shape, so it is the
    one signal that separates them from the usage ALONE. When reasoning is
    non-zero but does not exceed completion the shape is genuinely ambiguous
    (disjoint usage can land there too), so this takes the LOWER bill and LABELS
    the row: an assumption is fine, a silent one is not. The label rides in
    price_snapshot, so every ambiguous row is identifiable after the fact and
    under-reports spend rather than inflating a number an operator may act on.
    """
    if reasoning <= 0:
        return completion, "out=completion"
    if reasoning > completion:
        return completion + reasoning, "out=disjoint"
    return completion, "out=enveloped(lower-bill-assumed)"


def review_price_snapshot(model: str, router_models_path: str = "",
                          usage: dict | None = None) -> str:
    """The exact rates behind one estimate, with the table revision that carried them.

    Stored beside the cost so a row is self-verifying: a reader can re-open
    router-models.json at that revision and reproduce the arithmetic. When
    `usage` is supplied the OUTPUT SHAPE this estimate assumed is recorded too
    (see `_billable_output`), so an ambiguous reasoning split is visible on the
    row instead of being a silent choice. Empty string when the model is
    unpriced (no claim to make).
    """
    rates = _review_price_rates(model, router_models_path)
    if not rates:
        return ""
    snap = (f"router-models.json/{_price_table_rev(router_models_path)}"
            f" in={rates.get('in')} out={rates.get('out')} cr={rates.get('cr')}")
    if isinstance(usage, dict):
        completion = _as_count(usage, "completion_tokens")
        reasoning = _as_count(_details(usage, "completion_tokens_details"),
                              "reasoning_tokens")
        if completion is not None and reasoning is not None:
            snap += " " + _billable_output(completion, reasoning)[1]
    return snap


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
