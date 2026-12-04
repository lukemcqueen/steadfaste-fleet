#!/usr/bin/env python3
"""orch-model-market-scan — daily deterministic re-price + re-order of the fleet router list.

Why this exists: the router spends money on POOL ORDER (first fit wins), and the
shared list config/router-models.json carries per-model $/M captured once
("captured" date). Prices move, so a daily job re-prices the list from the LIVE
OpenRouter catalog and re-orders each pool cheapest-first WITHIN its current,
pre-vetted candidate set — that is the "cheaper, same quality" guarantee: no new
model is ever introduced automatically, only the order of models that were
already approved for that tier is re-arranged by today's price.

UNITS: the live catalog prices per TOKEN; config/router-models.json (its prices,
policy ceilings and the hard $/M cap) is per MILLION. This script converts ONCE,
at the catalog boundary (price_for + the unvetted-candidate scan), so EVERY number
it writes or prints — invariant violations, the state file, the candidate alert —
is $/M. The state file is the cron's apply SOURCE, so a $/token leak there would
write 7e-08 for a $0.07/M model and make the whole routed set read as free.

WHAT THIS SCRIPT DOES (deterministic, stdlib-only, portable to macOS):
  1. Fetch the live OpenRouter catalog (urllib; no curl/GNU flags). Fall back to
     the jev catalog cache if the network is unavailable; exit 3 (could not
     verify) if neither is readable.
  2. Re-price every model in the list (prices + all pool members) from the catalog.
  3. Re-order each tier/specialty pool cheapest-first by blended(in+out) per M,
     stable (ties keep list order). Reordering only moves cheaper models to the
     head, so it can never raise a head above the baseline or a ceiling.
  4. Invariant check on the reordered list (same rules as router-pools.py
     --selftest): non-hard heads cheaper than baseline, every model within the
     hard $/M cap (a pool member whose price ROSE over the cap is a FAIL to
     report, never auto-applied), hard whitelist respected.
  5. NEW-UNVETTED-CANDIDATE alert: any catalog model cheaper than a pool's current
     head that is not already routed/candidate/rejected in the list is reported
     as a quality-alert candidate (never auto-adopted — it needs an A/B first).
     Free-tier candidates are classified by the list's `free_tier_policy`:
     only USEFUL (flash-class, general-purpose) free models are offered as
     candidates; audio/specialty free models (lyria, tts, image, ...) are
     dropped as junk and recorded in `free_tier_junk_dropped` in the state file.
  6. Compare the re-priced/reordered list to the committed list. If they differ,
     "apply pending" is set (the orch cron's governed apply step commits it).
  7. Write ~/.steadfaste-fleet/state/model-market.json with a stable `signature`
     (hash of prices+pools+candidates) so the cron's monitor-gate skips unchanged
     runs cost-free, plus a human-readable summary.

  PRICE-BASIS: every priced model comes from its CHEAPEST AVAILABLE endpoint, not
  the catalog's top-level price. The /models feed's top-level value is a
  REPRESENTATIVE figure that swings between upstreams (measured 2026-11-30:
  gpt-oss-20b read $0.075/$0.300 — Groq's endpoint — while the same model serves
  at $0.017/$0.085 on Darkbloom, a $0.375/M vs $0.102/M blended difference), so
  ceiling checks on it fire on an artifact. price_for() therefore prefers the
  min-blended (input+output) endpoint's OWN pair from each model's /endpoints
  feed — a price a real upstream currently offers. The top-level value is kept
  ONLY as a marked fallback: state["price_basis"] records per model
  "endpoints" | "no_allowed_endpoint" | "top_level_fallback", the latter when
  the endpoint feed failed (network/404/no valid endpoint) or when the offline
  cache is used. PROVIDER FILTER: the endpoint price is taken ONLY from
  providers on config/router-models.json -> provider_inclusions (the account's
  allowed-providers list, operator-maintained); a model whose endpoints are ALL
  outside the list gets basis "no_allowed_endpoint" and is reported unroutable
  (fail closed) — it is never priced from a top-level value that may itself
  come from a filtered upstream. Brand-new
  catalog models in the unvetted-candidate alert are still screened on the
  top-level price by design (alert-only figures, never applied).

  EXIT CODES:
  0 = live prices/order match the committed list (nothing to apply) — silent.
  1 = prices/order changed → an apply is warranted (report the delta).
  2 = quality alert only: new unvetted cheaper candidate(s) found, no apply pending.
  3 = could not verify — no catalog/cache readable, OR the re-priced list breaches
      an invariant (a model over the hard $/M cap, a head not below baseline /
      ceiling, or a listed model ABSENT from the live catalog) so it CANNOT be
      auto-applied. Violations fail closed to this code; they are listed in
      state/model-market.json for the operator, never applied.

This script only WRITES the state file; it does not commit, push, deploy, or edit
config/router-models.json. Applying a pending change is the orchestrator
cron's governed job (begin_change -> apply -> doctor -> commit -> push -> deploy).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

RC_OK = 0
RC_APPLY = 1
RC_ALERT = 2
RC_COULD_NOT_VERIFY = 3

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_URL = "https://openrouter.ai/api/v1/models"
ENDPOINTS_URL = "https://openrouter.ai/api/v1/models/%s/endpoints"
ENDPOINT_TIMEOUT = 15

STATE_PATH = os.environ.get("MODEL_MARKET_STATE", "").strip() or (
    str(Path.home() / ".steadfaste-fleet" / "state" / "model-market.json"))


def blended(price: dict) -> float | None:
    """$/M on the same basis as router-pools.py: input + output per million.

    Returns None for an absent/malformed price — NEVER 0.0. 0.0 would price a
    corrupt or unpriceable model as free, sort it to the head of every pool
    (reorder_pool), and make it the cheapest 'head' for the unvetted comparison,
    silently reordering the router list on bad data."""
    if not price:
        return None
    try:
        return float(price.get("in") or 0) + float(price.get("out") or 0)
    except (TypeError, ValueError):
        return None


def per_m(price: dict | None) -> dict | None:
    """Catalog $/token price -> the $/M value the list stores (x1e6, rounded 6dp).

    The live OpenRouter feed prices per TOKEN while config/router-models.json
    (and the policy hard cap) are per MILLION tokens. A direct dict compare (the
    old price_changed) or a blended-vs-cap test on raw catalog values was thus
    comparing different units by a factor of 1e6 — making price_changed always
    True (rc could never read 0 or 2) and the hard-cap check never fire.

    This is the ONLY conversion in the module, applied at the two points where
    catalog values enter: price_for() (every listed/routed model) and the
    unvetted-candidate scan. Everything downstream — blended(), the invariant
    messages, the state file — is therefore already $/M and must NOT be converted
    again (a second x1e6 would report a $4/M model as $4,000,000/M)."""

    if not price:
        return None
    try:
        return {"in": round(float(price.get("in") or 0) * 1e6, 6),
                "out": round(float(price.get("out") or 0) * 1e6, 6)}
    except (TypeError, ValueError):
        return None


def list_price_match(token: dict | None, listed: dict | None) -> bool:
    """True when a catalog price equals the list's price on an UNCHANGED model.

    Both sides are $/M (price_for converts the catalog's $/token once, at the
    boundary), so the comparison is unit-aligned. The committed list carries extra
    provenance keys per entry (e.g. cache_read) that the scan does not price;
    comparing whole dicts would make every model read as 'changed' even when its
    fresh-token price is identical, so price_changed could never return 0/2.
    Compare only the in/out the scan prices.
    """

    if not isinstance(token, dict) or not isinstance(listed, dict):
        return False
    try:
        return (round(float(token.get("in") or 0), 6) == round(float(listed.get("in") or 0), 6)
                and round(float(token.get("out") or 0), 6) == round(float(listed.get("out") or 0), 6))
    except (TypeError, ValueError):
        return False


def default_list() -> Path:
    """The pricing list, repo checkout first, deployed copy second (like the pool tool)."""
    for candidate in (REPO_ROOT / "config" / "router-models.json",
                      Path.home() / ".steadfaste-fleet" / "config" / "router-models.json"):
        if candidate.is_file():
            return candidate
    return REPO_ROOT / "config" / "router-models.json"


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, f"{path}: {exc}"


def fetch_catalog() -> dict:
    """Live OpenRouter catalog -> {provider: {"models": {bare: {cost: {input, output}}}}}.

    The top-level pricing written here is the REPRESENTATIVE /models value (it
    swings between upstreams); the authoritative price basis for PRICED models is
    the per-model /endpoints feed, fetched by enrich_endpoints(). Raises
    RuntimeError on network failure so the caller can fall back to cache.
    """
    req = urllib.request.Request(CATALOG_URL, headers={"User-Agent": "steadfaste-fleet-model-scan"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out: dict = {}
    for m in data.get("data", []):
        mid = str(m.get("id", ""))
        provider, _, bare = mid.partition("/")
        if not bare:
            continue
        p = m.get("pricing") or {}
        out.setdefault(provider, {}).setdefault("models", {})[bare] = {
            "cost": {"input": float(p.get("prompt", 0) or 0),
                     "output": float(p.get("completion", 0) or 0)}}
    return out


def catalog_cache_paths() -> list:
    env = os.environ.get("JEV_CATALOG_CACHE", "").strip()
    paths = [Path(env)] if env else []
    paths += [Path.home() / ".hermes" / "models_dev_cache.json",
              Path.home() / ".cache" / "jev" / "models_dev.json"]
    return paths


def _cache_shape_ok(raw) -> bool:
    """True iff raw is {provider: {"models": {bare: {"cost": {...}}}}} — the shape
    both fetch_catalog() (live) and the Jev plugin cache (/v1/models) write. A
    cache of any other shape would make price_for() silently return empty prices
    for every model, so we reject it loudly instead of trusting an unknown shape."""
    if not isinstance(raw, dict):
        return False
    for prov, body in raw.items():
        if not isinstance(body, dict) or not isinstance(body.get("models"), dict):
            return False
        for bare, entry in body["models"].items():
            if not isinstance(entry, dict) or not isinstance(entry.get("cost"), dict):
                return False
    return True


def get_catalog() -> tuple[dict, str]:
    """Live catalog, falling back to a validated plugin cache; raises on total failure.

    Every rejection (live fetch, missing cache path, unparsable cache, wrong cache
    shape) is recorded with its reason and surfaced in the final exception, so a
    corrupt/misshapen cache is distinguishable from no cache at all — never a silent
    'nothing to do'."""
    reasons: list = []
    try:
        return fetch_catalog(), "live"
    except Exception as exc:  # noqa: BLE001 - network can fail many ways; fall back
        reasons.append(f"live HTTP fetch failed: {exc}")
    for path in catalog_cache_paths():
        if not path.is_file():
            reasons.append(f"{path}: cache file not present")
            continue
        raw, err = load_json(path)
        if raw is None:
            reasons.append(f"{path}: unparsable ({err})")
            continue
        if not _cache_shape_ok(raw):
            reasons.append(f"{path}: unexpected shape (expected {{provider: {{models: {{bare: {{cost: ...}}}}}}}})")
            continue
        return raw, f"cache {path}"
    raise RuntimeError("no catalog available; every source rejected:\n  " + "\n  ".join(reasons))


def price_for(catalog: dict, model: str) -> dict:
    """Look up {in, out} $/M prices for a model in the catalog.

    List ids are 'openrouter:<provider>/<model>' (or '<provider>/<model>'): strip
    any 'label:' routing prefix, then split the remainder on the FIRST '/' into
    provider + bare model id, and index the catalog by provider -> models -> id.

    PRICE-BASIS: an enriched per-model endpoint price (catalog[provider]
    ["endpoints"][bare], the min-blended pair a real upstream currently offers)
    wins over the catalog's top-level representative price. price_source()
    reports which basis was used.

    The catalog prices per TOKEN; this converts ONCE (per_m) so every consumer —
    the invariant messages, the state file the cron applies from, the unvetted
    alert — is on the same $/M basis as config/router-models.json.
    """
    mid = model
    if ":" in mid:
        mid = mid.split(":", 1)[1]
    provider, _, bare = mid.partition("/")
    if not provider or not bare:
        return {}
    prov = catalog.get(provider) or {}
    entry = ((prov.get("endpoints") or {}).get(bare)
             or (prov.get("models") or {}).get(bare))
    if entry and entry.get("cost"):
        c = entry["cost"]
        return per_m({"in": float(c.get("input", 0) or 0),
                      "out": float(c.get("output", 0) or 0)}) or {}
    return {}


def _norm_provider(name) -> str:
    """Normalize a provider name for matching: lowercase, alphanumeric only.

    The /endpoints feed reports DISPLAY names ('Amazon Bedrock', 'Google')
    while config/router-models.json -> provider_inclusions is operator-written;
    matching is case/space/punctuation-insensitive, so 'Amazon Bedrock' matches
    'amazonbedrock' and 'Google Vertex AI' matches 'googlevertexai'.
    """

    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def _endpoint_min_from_payload(payload, allowed=None) -> tuple:
    """Cheapest AVAILABLE endpoint of a model from its /endpoints feed.

    Feed shape: {"data": {"id": "provider/model", "endpoints": [
        {"pricing": {"prompt": "0.000000017", "completion": "0.000000085", ...},
         "provider_name": "Azure", ...}}, ...]}
    — pricing values are STRINGS (hence the float()). Returns the min-BLENDED
    (input+output) endpoint's OWN {input, output} pair in raw $/TOKEN, so the
    price is one a real upstream currently offers (never per-axis minima from
    different endpoints). Endpoints priced below zero are dynamic-pricing
    sentinels (-1/-1) and are NOT a real price, so they are skipped; a genuinely
    free endpoint (0/0) is kept.

    PROVIDER FILTER: when `allowed` (config/router-models.json ->
    provider_inclusions, the account's allowed-providers list) is given, an
    endpoint whose normalized provider_name is not in the normalized allowed set
    is skipped — the account cannot route to it, so its price must not feed the
    cost guard. Returns (pair|None, filtered_all): filtered_all is True when
    endpoints EXISTED but every one was filtered by the allowed set — the model
    is unroutable on this key, and the caller records basis 'no_allowed_endpoint'
    (never a top-level price, which may itself come from a filtered upstream).
    """
    if not isinstance(payload, dict):
        return None, False
    data = payload.get("data")
    eps = (data.get("endpoints") or []) if isinstance(data, dict) else []
    if not eps:
        return None, False
    allowed_norm = {_norm_provider(x) for x in allowed} if allowed else None
    best = None
    filtered_all = False
    for ep in eps:
        if not isinstance(ep, dict):
            continue
        pname = ep.get("provider_name")
        if allowed_norm is not None and _norm_provider(pname) not in allowed_norm:
            filtered_all = True
            continue
        pricing = ep.get("pricing")
        if not isinstance(pricing, dict):
            continue
        try:
            inp = float(pricing.get("prompt", 0) or 0)
            out = float(pricing.get("completion", 0) or 0)
        except (TypeError, ValueError):
            continue
        if inp < 0 or out < 0:
            continue
        if best is None or (inp + out) < (best[0] + best[1]):
            best = (inp, out)
    if best is None:
        return None, filtered_all
    return {"input": best[0], "output": best[1]}, False


def endpoint_min_price(model_id: str, allowed=None, timeout: int = ENDPOINT_TIMEOUT) -> tuple:
    """Fetch one model's /endpoints feed; returns (pair|None, reason).

    reason ∈ {'ok', 'no_allowed_endpoint', 'no_valid_endpoint', 'fetch_failed'}:
      * 'no_allowed_endpoint' — the feed resolved but every endpoint's provider
        is outside `allowed`: the model cannot be served on this key.
      * 'no_valid_endpoint' — the feed resolved but had no usable price
        (dynamic sentinels only).
      * 'fetch_failed' — ANY network/404/parse failure.
    None is only ever returned with a non-'ok' reason, so the caller can never
    mistake a filtered-out price for a real one, and a flaky feed can never
    fabricate a price or block a run (it degrades to the marked fallback).
    """
    url = ENDPOINTS_URL % urllib.parse.quote(model_id, safe="/")
    req = urllib.request.Request(url, headers={"User-Agent": "steadfaste-fleet-model-scan"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - any fetch/parse failure degrades to the marked fallback
        return None, "fetch_failed"
    pair, filtered_all = _endpoint_min_from_payload(payload, allowed)
    if pair is not None:
        return pair, "ok"
    return None, ("no_allowed_endpoint" if filtered_all else "no_valid_endpoint")


def enrich_endpoints(catalog: dict, model_ids: list, allowed=None) -> tuple[dict, dict, int]:
    """Price-basis enrichment: fetch the /endpoints feed for every PRICED model
    and store the min-blended ALLOWED-provider pair under
    catalog[provider]["endpoints"][bare].

    Only the models the scan prices (listed + routed + candidate + rejected) are
    fetched — never the whole catalog (hundreds of models). `allowed` is
    config/router-models.json -> provider_inclusions: an endpoint whose provider
    is not on the list is skipped, so the stored price is one the account can
    actually reach. Returns (catalog, basis, failures): basis maps each input id
    to "endpoints" | "no_allowed_endpoint" | "top_level_fallback"; failures
    counts the models whose feed did not resolve to a usable ALLOWED endpoint.
    A model with NO allowed endpoint gets basis "no_allowed_endpoint" and NO
    price — it is reported unroutable by the caller, never priced from the
    top-level value (which may itself come from a filtered upstream). A
    fetch/parse failure still degrades to the OLD top-level basis visibly, so a
    partial network outage degrades instead of failing the run.
    """
    basis: dict = {}
    failures = 0
    for mid in model_ids:
        bare = mid.split(":", 1)[1] if ":" in mid else mid
        provider, _, name = bare.partition("/")
        if not provider or not name:
            basis[mid] = "top_level_fallback"
            failures += 1
            continue
        ep, reason = endpoint_min_price(bare, allowed)
        if ep is None:
            basis[mid] = (
                "no_allowed_endpoint" if reason == "no_allowed_endpoint"
                else "top_level_fallback")
            failures += 1
            continue
        catalog.setdefault(provider, {}).setdefault("endpoints", {})[name] = {"cost": ep}
        basis[mid] = "endpoints"
    return catalog, basis, failures


def price_source(catalog: dict, model: str) -> str:
    """Where price_for() took the price from: 'endpoints' (the min-blended
    /endpoints pair), 'top_level_fallback' (the /models representative price),
    or '' when the model has no price at all. Recorded per model in the state
    file so a fallback is never silent.
    """
    mid = model
    if ":" in mid:
        mid = mid.split(":", 1)[1]
    provider, _, bare = mid.partition("/")
    if not provider or not bare:
        return ""
    prov = catalog.get(provider) or {}
    if ((prov.get("endpoints") or {}).get(bare) or {}).get("cost"):
        return "endpoints"
    if ((prov.get("models") or {}).get(bare) or {}).get("cost"):
        return "top_level_fallback"
    return ""


def reorder_pool(models: list, prices: dict) -> list:
    """Stable sort cheapest-first by blended $/M (in+out). Never drops a model.

    Unpriceable models (blended None) are pushed to the END, stable, so a model
    with no/ corrupt price can never become a pool head (a 0.0 sort would put it
    first and mislead the head comparisons + unvetted scan)."""
    keyed = [(blended(prices.get(m, {})), idx, m) for idx, m in enumerate(models)]
    return [m for _, _, m in sorted(
        keyed,
        key=lambda t: (t[0] is None, t[0] if t[0] is not None else float("inf"), t[1]))]


def signature(doc: dict) -> str:
    """Stable hash of the parts that decide whether an apply is warranted."""
    blob = {
        "captured": str(doc.get("captured", "")),
        "prices": doc.get("prices", {}),
        "tiers": doc.get("tiers", {}),
    }
    raw = json.dumps(blob, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def classify_free_tier(model_id: str, blended_usd_per_m: float, junk_tokens) -> str:
    """Classify a free-tier catalog candidate as 'useful' or 'junk'.

    The fleet only wants USEFUL free-tier models — the deepseek-flash class:
    cheap, general-purpose text/code chat models. An audio/specialty free model
    (lyria, tts, image, embedding, ...) is junk for this fleet and must not be
    surfaced as an unvetted candidate (it would be offered for an A/B that can
    never run).

    The classification is ID-TOKEN based (not catalog-metadata based) so it is
    deterministic across the live catalog AND the cache fallback, which carry
    different metadata shapes. `junk_tokens` comes from the list's
    `free_tier_policy.junk_id_tokens` block — operator-extensible in config.

    Returns 'junk' when the model is free AND its id contains a junk token;
    'useful' when it is free and does not; '' when it is NOT free (paid
    candidates are out of scope for this filter and keep the existing alert
    path).
    """
    if blended_usd_per_m != 0.0:
        return ""  # not free -> paid candidate, filter does not apply
    low = model_id.lower()
    for token in junk_tokens or []:
        if token and token in low:
            return "junk"
    return "useful"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--json" in argv:
        argv.remove("--json")
        want_json = True
    else:
        want_json = False

    list_path = default_list()
    doc, err = load_json(list_path)
    if doc is None:
        print(f"COULD NOT VERIFY: cannot read list: {err}", file=sys.stderr)
        return RC_COULD_NOT_VERIFY

    # The cost guard prices from endpoints ONLY on the account's allowed
    # providers. The list is operator-maintained in the artifact (the account's
    # privacy page is not machine-readable): without it the guard cannot know
    # which endpoints are reachable, so fail closed on a missing/empty list.
    inclusions = doc.get("provider_inclusions")
    if not isinstance(inclusions, list) or not inclusions:
        print("COULD NOT VERIFY: config/router-models.json has no non-empty "
              "provider_inclusions (the account's allowed-providers list) — the "
              "cost guard cannot price only from reachable endpoints without it",
              file=sys.stderr)
        return RC_COULD_NOT_VERIFY

    try:
        catalog, src = get_catalog()
    except RuntimeError as exc:
        print(f"COULD NOT VERIFY: {exc}", file=sys.stderr)
        return RC_COULD_NOT_VERIFY

    prices_old = dict(doc.get("prices") or {})
    tiers_old = doc.get("tiers") or {}
    policy = doc.get("policy") or {}
    baseline = doc.get("baseline")
    hard_cap = (policy.get("hard") or {}).get("max_price_usd_per_m")
    whitelist = set(doc.get("hard_whitelist") or [])

    # 1+2. Re-price every listed model + every pool member from the catalog.
    routed = {m for specs in tiers_old.values() for models in specs.values() for m in models}
    candidates = set(doc.get("candidates") or {})
    rejected = set(doc.get("rejected") or {})
    models_to_price = sorted(set(prices_old) | routed | candidates | rejected)
    if src == "live":
        # PRICE-BASIS: price from each model's /endpoints feed (min-blended
        # endpoint pair), not the /models top-level representative price.
        catalog, price_basis, ep_failures = enrich_endpoints(catalog, models_to_price, allowed=inclusions)
    else:
        # Offline cache has no endpoint feeds: everything is honestly marked.
        price_basis = {m: "top_level_fallback" for m in models_to_price}
        ep_failures = len(models_to_price)

    # 2a. A model whose endpoints are ALL outside provider_inclusions cannot be
    #     served on this key. It must never be priced from the top-level value
    #     (which may itself come from a filtered upstream), so it is dropped
    #     from the re-priced list entirely and reported as unroutable below —
    #     the run fails closed, never silently priced from an unreachable
    #     upstream. (Offline cache: every basis is top_level_fallback, so this
    #     set is empty by construction — the degraded path cannot filter.)
    no_allowed = {m for m, b in price_basis.items() if b == "no_allowed_endpoint"}
    prices_new = {}
    missing = []
    for model in models_to_price:
        if model in no_allowed:
            continue  # unroutable on this key — no endpoint on provider_inclusions
        price = price_for(catalog, model)
        if not price:
            missing.append(model)
            continue
        prices_new[model] = price

    # 3. Re-order pools cheapest-first within their existing candidate set.
    tiers_new = {}
    violations = []
    # SCOPE: only a model the list actually ROUTES can be a violation. A model
    # parked in `rejected` or `candidates` is policy-parked BY DESIGN — kept so a
    # re-promotion stays a one-file edit, never routed — so "not routable on this
    # key" is its expected state, not a breach, and the remedy this message asks
    # for ("remove it from pools") is already applied. Firing on it wedges rc=3 on
    # every run for a condition nobody can clear, which silently stops the daily
    # apply (measured 2026-12-03/04: all eight models the 2026-12-03 provider audit
    # parked). Parked models are still RECORDED in state["no_allowed_endpoint_models"]
    # and printed in the summary, so nothing is hidden — only the rc gate is scoped.
    # This mirrors the hard-cap loop below, which already skips `rejected`.
    violation_scope = routed | whitelist | ({baseline} if baseline else set())
    for model in sorted(no_allowed & violation_scope):
        violations.append(
            f"{model} has no endpoint on an included provider (provider_inclusions) — "
            "not routable on this key; remove it from pools or add its provider")
    base_price = blended(prices_new.get(baseline, {}))
    for tier, specs in tiers_old.items():
        ceiling = (policy.get(tier) or {}).get("max_multiple_of_baseline")
        tiers_new[tier] = {}
        for spec, models in specs.items():
            ordered = reorder_pool(models, prices_new)
            tiers_new[tier][spec] = ordered
            head = ordered[0] if ordered else None
            if not head:
                continue
            head_price = blended(prices_new.get(head, {}))
            if head_price is None:
                continue  # unpriceable head -> already in missing_models; can't validate invariants
            if tier != "hard" and base_price and head_price >= base_price:
                violations.append(f"{tier}/{spec} head {head} (${head_price:.3f}/M) not below baseline ${base_price:.3f}/M")
            if ceiling is not None and base_price and head_price > base_price * float(ceiling):
                violations.append(f"{tier}/{spec} head {head} over {float(ceiling):g}x ceiling")
            if tier == "hard" and (policy.get("hard") or {}).get("whitelist_only") and head not in whitelist:
                violations.append(f"{tier}/{spec} head {head} not on the hard whitelist")

    # 4. Hard $/M cap: any non-rejected listed/routed model over the cap is a FAIL,
    #    never auto-presented (a price that ROSE over the cap must be dropped by hand).
    if hard_cap is not None:
        for model, price in prices_new.items():
            if model in rejected:
                continue
            bm = blended(price)  # already $/M (price_for converts at the catalog boundary)
            if bm is None:
                continue  # unpriceable -> already in missing_models; don't score as $0
            if bm > float(hard_cap):
                violations.append(f"{model} is ${bm:.3f}/M, above the ${float(hard_cap):.2f}/M hard cap")

    # 4b. A model the live catalog no longer lists is NOT a price move: we cannot
    #     verify it is servable, so the re-priced list must never be auto-applied.
    #     Without this, a vanished id was only printed as 'unpriceable : [...]'
    #     while the exit code still reported a routine apply (1 = apply_pending,
    #     because prices_new.get(k) is None != the old price), and reorder_pool()
    #     sank it to the back of its pool — leaving a dead id in the list AND in
    #     the host's model.default, with no gate anywhere in between.
    for model in missing:
        if model in no_allowed:
            continue  # already reported as unroutable (no endpoint on provider_inclusions)
        violations.append(
            f"{model} is not in the live catalog (no price) — cannot verify it is servable")

    # 5. NEW unvetted cheaper candidates: catalog models cheaper than a pool head
    #    that are not already routed/candidate/rejected. Quality gated: report only.
    existing = routed | candidates | rejected | set(prices_new)
    alerts = {}
    junk_dropped = []
    junk_tokens = (doc.get("free_tier_policy") or {}).get("junk_id_tokens") or []
    for tier, specs in tiers_new.items():
        for spec, models in specs.items():
            if not models:
                continue
            head_price = blended(prices_new.get(models[0], {}))
            if not head_price:
                continue
            cheaper = []
            for provider, prov in catalog.items():
                for bare, entry in (prov.get("models") or {}).items():
                    c = entry.get("cost")
                    if not c:
                        continue
                    pm = per_m({"in": float(c.get("input", 0) or 0),
                                "out": float(c.get("output", 0) or 0)})
                    if pm is None:
                        continue
                    pb = blended(pm)  # $/M — the same basis as head_price
                    if pb is None:
                        continue
                    # pb >= 0: providers price dynamic-pricing metas as -1/-1
                    # sentinels (blended -2e6 $/M, always negative), which are not a
                    # lower REAL price and must never be offered for an A/B that
                    # cannot run. Real catalog prices are non-negative, so >= 0
                    # keeps the sentinels out while a genuinely $0.00/M free model
                    # (blended 0.0) is still a real cheaper candidate and is kept.
                    if pb >= 0 and pb < head_price:
                        full = f"{provider}/{bare}"
                        if full in existing:
                            continue
                        # Free-tier filter: only USEFUL (flash-class, general-
                        # purpose) free models may be offered as candidates. A
                        # free audio/specialty model is junk for a text/code
                        # fleet — drop it (recorded in state, so the operator
                        # still sees what was excluded). Paid candidates are
                        # untouched by this filter.
                        tier_kind = classify_free_tier(full, pb, junk_tokens)
                        if tier_kind == "junk":
                            if full not in junk_dropped:
                                junk_dropped.append(full)
                            continue
                        cheaper.append((pb, full, pm["in"], pm["out"]))
            if cheaper:
                cheaper.sort(key=lambda t: t[0])
                alerts[f"{tier}/{spec}"] = [
                    {"model": full, "blended": round(pb, 4),
                     "in": round(i, 4), "out": round(o, 4),
                     "vs_head_usd": round(head_price - pb, 4)}
                    for pb, full, i, o in cheaper[:5]]

    # 6. Did prices or order change vs the committed list? Compare on the SAME
    #    $/M basis (catalog $/token converted via per_m) — a raw compare of
    #    $/token against the list's $/M would be unequal for every model, so the
    #    rc ladder could never return 0 (nothing to do) or 2 (alert only).
    order_changed = tiers_new != tiers_old
    price_changed = any(not list_price_match(prices_new.get(k), v)
                        for k, v in prices_old.items())
    apply_pending = bool(order_changed or price_changed)

    # 7. Write state + signature for the cron gate.
    refreshed_doc = dict(doc)
    refreshed_doc["captured"] = "live daily scan"
    refreshed_doc["prices"] = prices_new
    refreshed_doc["tiers"] = tiers_new
    state = {
        "captured": "live daily scan",
        "catalog_source": src,
        "price_unit": "usd_per_million",
        "price_basis": {m: price_basis.get(m, "") for m in prices_new},
        "provider_inclusions": inclusions,
        "no_allowed_endpoint_models": sorted(no_allowed),
        "list": str(list_path),
        "prices": prices_new,
        "tiers": tiers_new,
        "order_changed": order_changed,
        "price_changed": price_changed,
        "apply_pending": apply_pending,
        "missing_models": missing,
        "violations": violations,
        "unvetted_cheaper_candidates": alerts,
        "signature": signature(refreshed_doc),
    }
    if doc.get("free_tier_policy"):
        state["free_tier_junk_dropped"] = junk_dropped
    try:
        Path(STATE_PATH).parent.mkdir(parents=True, exist_ok=True)
        Path(STATE_PATH).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"COULD NOT VERIFY: cannot write state {STATE_PATH}: {exc}", file=sys.stderr)
        return RC_COULD_NOT_VERIFY

    if violations:
        # An invariant violation (a model over the hard cap, or a head not below
        # baseline/ceiling) means the re-priced list is NOT safe to auto-apply —
        # fail closed as 'could not verify', never present it as a normal apply
        # or a quality alert. The violations are in the state file for the operator.
        rc = RC_COULD_NOT_VERIFY
    elif apply_pending:
        rc = RC_APPLY
    elif alerts:
        rc = RC_ALERT
    else:
        rc = RC_OK

    summary = {
        "rc": rc,
        "signature": state["signature"],
        "apply_pending": apply_pending,
        "order_changed": order_changed,
        "price_changed": price_changed,
        "catalog_source": src,
        "endpoint_fetch_failures": ep_failures,
        "violations": len(violations),
        "unvetted_candidates": len(alerts),
        "missing_models": missing,
    }
    if want_json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"model market scan: captured from {src} ({state['captured']})")
        print(f"  signature      : {state['signature']}")
        print(f"  apply_pending  : {apply_pending} (prices {price_changed}, order {order_changed})")
        print(f"  violations     : {violations if violations else 'none'}")
        parked_unroutable = sorted(no_allowed - violation_scope)
        if parked_unroutable:
            print(f"  unroutable/parked (not routed — no rc gate): {parked_unroutable}")
        if missing:
            print(f"  unpriceable    : {missing}")
        if ep_failures:
            priced_n = len(models_to_price) - ep_failures
            print(f"  price basis    : {priced_n}/{len(models_to_price)} from /endpoints, "
                  f"{ep_failures} top-level fallback(s) — see state['price_basis']")
        if alerts:
            print(f"  NEW cheaper unvetted candidates (quality-alert, NOT auto-adopted):")
            for spec, cands in alerts.items():
                print(f"    {spec}: " + ", ".join(f"{c['model']} (${c['blended']}/M)" for c in cands))
        if junk_dropped:
            print(f"  free-tier junk dropped (audio/specialty, not candidates): {junk_dropped}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
