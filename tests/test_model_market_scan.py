"""Hermetic tests for the model-market scan (orch-model-market-scan.py).

No network, no ambient HOME/repo state: the module's catalog source and list
path are monkeypatched to synthetic inputs, and MODEL_MARKET_STATE is
redirected to a tmp file. Proves the deterministic re-price / re-order /
unvetted-candidate logic the daily cron relies on.

WHAT IT LOADS, AND FROM WHERE — stated here because the review window for this
test sees only this test, and it must not lean on a sibling that window cannot see:

  * It loads (rather than imports) `ops/scripts/manage/orch-model-market-scan.py`
    by a path derived from this file's own location — `Path(__file__).resolve().parents[1]`
    — so it resolves in the repo AND in a deployed tree, never depending on cwd or `sys.path`.
  * That sibling is provided in this same range by commit 4338f864
    (`rename(router-layer): take the upstream product token out of our file names`).
  * If the sibling is ABSENT, a test calling `load_scan()` fails loudly with
    FileNotFoundError. Intended: this test must not pass by skipping.
"""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN = ROOT / "ops" / "scripts" / "manage" / "orch-model-market-scan.py"


def load_scan():
    spec = importlib.util.spec_from_file_location("orch_model_market_scan", SCAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Catalog prices are $/TOKEN (the live OpenRouter feed) while the config list
# stores $/M = round($/token * 1e6, 6). The scanner CONVERTS ONCE at the catalog
# boundary (price_for) so every value it emits — violations, the state file, the
# unvetted-candidate figures — is on the list's $/M basis. SYNTH_CATALOG stays in
# the feed's $/token form on purpose: it is what the live catalog hands us.
SYNTH_CATALOG = {
    "fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},    # $/M 0.30
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},   # $/M 0.15
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},    # $/M 0.90
        "zeta":  {"cost": {"input": 0.00000001, "output": 0.00000001}},  # $/M 0.02 (unvetted cheap)
    }}
}


def _list_doc(beta_first=True):
    head, tail = ("beta", "alpha") if beta_first else ("alpha", "beta")
    return {
        "captured": "test",
        "baseline": "openrouter:fakeprov/gamma",  # baseline is the session default, above pool heads
        # REQUIRED by the cost guard (main() fails closed without it): the
        # account's allowed-providers list. The synthetic catalog's provider is
        # 'fakeprov', which must be on the list or every model reads unroutable.
        "provider_inclusions": ["fakeprov"],
        "policy": {
            "medium": {"max_multiple_of_baseline": 2.0},
            "hard": {"max_price_usd_per_m": 3.0, "whitelist_only": False},
        },
        "prices": {
            # cache_read is a real provenance field the committed list carries on
            # every entry (cached-read pricing); it is NOT a fresh-token price the
            # scan prices, so it must not make an unchanged model read as 'changed'.
            "openrouter:fakeprov/alpha": {"in": 0.1, "out": 0.2, "cache_read": 0.0},
            "openrouter:fakeprov/beta": {"in": 0.05, "out": 0.10, "cache_read": 0.0},
            "openrouter:fakeprov/gamma": {"in": 0.4, "out": 0.5, "cache_read": 0.0},
        },
        "tiers": {"medium": {"coding": [f"openrouter:fakeprov/{head}", f"openrouter:fakeprov/{tail}"]}},
    }


def test_price_for_resolves_prefix_provider_bare():
    mod = load_scan()
    got = mod.price_for(SYNTH_CATALOG, "openrouter:fakeprov/alpha")
    assert got == {"in": 0.1, "out": 0.2}  # $/M (catalog $/token x1e6)
    # bare form without a routing prefix
    assert mod.price_for(SYNTH_CATALOG, "fakeprov/gamma") == {"in": 0.4, "out": 0.5}
    # unknown model -> empty
    assert mod.price_for(SYNTH_CATALOG, "openrouter:missing/nope") == {}


def test_reorder_pool_cheapest_first_stable():
    mod = load_scan()
    prices = {"openrouter:fakeprov/alpha": {"in": 0.1, "out": 0.2},
              "openrouter:fakeprov/beta": {"in": 0.05, "out": 0.10}}
    order = mod.reorder_pool(["openrouter:fakeprov/alpha", "openrouter:fakeprov/beta"], prices)
    # cheapest (beta, 0.15) first even though alpha was first in the input
    assert order == ["openrouter:fakeprov/beta", "openrouter:fakeprov/alpha"]
    # stable: ties keep input order
    tie_prices = {"openrouter:fakeprov/alpha": {"in": 0.1, "out": 0.2},
                  "openrouter:fakeprov/gamma": {"in": 0.1, "out": 0.2}}  # gamma == alpha price
    tie = mod.reorder_pool(["openrouter:fakeprov/alpha", "openrouter:fakeprov/gamma"], tie_prices)
    assert tie == ["openrouter:fakeprov/alpha", "openrouter:fakeprov/gamma"]


def test_scan_detects_reorder_and_unvetted(tmp_path, monkeypatch):
    mod = load_scan()
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc(beta_first=False)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (SYNTH_CATALOG, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    # alpha is head in input but beta is cheaper -> reorder pending -> REORDER (1)
    assert rc == 1
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["apply_pending"] is True
    assert state["order_changed"] is True
    # beta promoted to head, alpha demoted
    assert state["tiers"]["medium"]["coding"][0] == "openrouter:fakeprov/beta"
    # zeta (0.02) is cheaper than the new head beta (0.15) and not in the list -> alert
    assert state["unvetted_cheaper_candidates"]
    assert any(
        c["model"] == "fakeprov/zeta"
        for cands in state["unvetted_cheaper_candidates"].values() for c in cands
    )


def test_scan_noop_when_unchanged(tmp_path, monkeypatch):
    mod = load_scan()
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc(beta_first=True)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    # catalog WITHOUT the cheap unvetted 'zeta' -> no alert, prices match the list
    noop_catalog = {"fakeprov": {"models": {
        m: e for m, e in SYNTH_CATALOG["fakeprov"]["models"].items() if m != "zeta"
    }}}
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (noop_catalog, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    # list is already beta-first (cheapest head), prices match, no cheaper unvetted -> no-op
    assert rc == 0
    assert json.loads(state_path.read_text(encoding="utf-8"))["apply_pending"] is False


def _isolate_home(monkeypatch, tmp_path):
    # Point every Path.home() lookup at the sandbox so catalog_cache_paths() never
    # sees the host's real ~/.hermes / ~/.cache Jev caches.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)


def test_get_catalog_falls_back_to_valid_jev_cache(tmp_path, monkeypatch):
    mod = load_scan()
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "fetch_catalog", lambda: (_ for _ in ()).throw(RuntimeError("no network")))
    cache = tmp_path / "env-cache.json"
    # real Jev plugin cache shape: {provider: {models: {bare: {cost: {...}}}}}
    cache.write_text(json.dumps(SYNTH_CATALOG), encoding="utf-8")
    monkeypatch.setenv("JEV_CATALOG_CACHE", str(cache))

    cat, src = mod.get_catalog()
    assert src == f"cache {cache}"
    # price_for resolves from the validated cache — not silently empty/missing
    assert mod.price_for(cat, "openrouter:fakeprov/alpha") == {"in": 0.1, "out": 0.2}


def test_get_catalog_rejects_corrupt_and_misshapen_cache_with_reasons(tmp_path, monkeypatch):
    mod = load_scan()
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "fetch_catalog", lambda: (_ for _ in ()).throw(RuntimeError("no network")))

    corrupt = tmp_path / "env-cache.json"
    corrupt.write_text("{not json", encoding="utf-8")  # in JEV_CATALOG_CACHE slot
    wrong = tmp_path / ".hermes" / "models_dev_cache.json"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_text(json.dumps({"flat": [1, 2, 3]}), encoding="utf-8")  # misshapen cache slot
    monkeypatch.setenv("JEV_CATALOG_CACHE", str(corrupt))

    try:
        mod.get_catalog()
        assert False, "get_catalog must raise, not silently return a bad/empty catalog"
    except RuntimeError as exc:
        msg = str(exc)
        # each rejection is recorded with its reason — corrupt vs wrong-shape vs missing
        assert "unparsable" in msg and "env-cache.json" in msg
        assert "unexpected shape" in msg and "models_dev_cache" in msg
        assert "not present" in msg  # the missing ~/.cache/jev path is surfaced too


def test_reorder_pool_unpriceable_sinks_to_end():
    mod = load_scan()
    # gamma has no price in the prices dict -> blended None -> must sink to the end,
    # never become pool head (a 0.0 blend would wrongly sort it first as 'free').
    ordered = mod.reorder_pool(
        ["openrouter:fakeprov/alpha", "openrouter:fakeprov/gamma", "openrouter:fakeprov/beta"],
        {"openrouter:fakeprov/alpha": {"in": 0.1, "out": 0.2},
         "openrouter:fakeprov/beta": {"in": 0.05, "out": 0.10}})
    assert ordered == ["openrouter:fakeprov/beta", "openrouter:fakeprov/alpha", "openrouter:fakeprov/gamma"]
    # blended of an absent/malformed price is None, never 0.0
    assert mod.blended({}) is None
    assert mod.blended({"in": "abc", "out": 1}) is None


def test_scan_violation_fails_closed(tmp_path, monkeypatch):
    mod = load_scan()
    # catalog has a 'delta' whose $/M (token * 1e6) is over the list's hard cap:
    # token 0.000002 in + 0.000002 out -> $4.0/M > the $3.0/M cap.
    viol_catalog = {"fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},
        "delta": {"cost": {"input": 0.000002, "output": 0.000002}},   # $/M 4.0 > 3.0 cap
    }}}
    doc = _list_doc(beta_first=True)
    doc["tiers"]["medium"]["coding"].append("openrouter:fakeprov/delta")
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(doc), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (viol_catalog, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    # violation present AND an apply would be pending -> fail CLOSED (3), never
    # misreported as a normal apply (1) or a quality alert (2)
    assert rc == 3
    st = json.loads(state_path.read_text(encoding="utf-8"))
    assert st["violations"], "expected a violation to be recorded"
    assert any("hard cap" in v for v in st["violations"])


def test_scan_missing_model_fails_closed(tmp_path, monkeypatch):
    """A listed model absent from the live catalog must FAIL CLOSED (3).

    Measured defect this pins: an id that had vanished from the catalog was only
    printed as 'unpriceable : [...]' and left the exit code untouched — the rc
    ladder weighed violations/apply/alerts but never `missing` — so the run
    reported a routine price apply (1). Meanwhile reorder_pool() silently sank
    the dead id to the back of its pool, and nothing removed it from the list or
    from the host's model.default. A model the fleet cannot serve is not a price
    move: it is a could-not-verify.
    """
    mod = load_scan()
    doc = _list_doc(beta_first=True)          # beta head, already cheapest
    doc["tiers"]["medium"]["coding"].append("openrouter:fakeprov/ghost")
    doc["prices"]["openrouter:fakeprov/ghost"] = {"in": 0.02, "out": 0.02}
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(doc), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (SYNTH_CATALOG, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    st = json.loads(state_path.read_text(encoding="utf-8"))
    assert st["missing_models"] == ["openrouter:fakeprov/ghost"]
    assert rc == 3, (
        "a model absent from the live catalog must fail closed, not ride a normal apply"
    )
    assert any("not in the live catalog" in v for v in st["violations"]), (
        "the missing model must be recorded as a violation, not only as 'unpriceable'"
    )


def test_scan_ignores_sentinel_dynamic_pricing(tmp_path, monkeypatch):
    """Providers list dynamic-pricing metas as sentinel -1/-1 (blended -2.0).

    -2.0 is truthy in Python and '<' any real head, so a naive 'if pb and
    pb < head_price' admits them as 'cheaper candidates'. A sentinel is not a
    lower REAL price — it must never appear in the unvetted alert (it would be
    reported to the operator for an A/B that can never run).
    """
    mod = load_scan()
    cat = {"fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},    # $/M 0.30
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},   # $/M 0.15 head
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},    # $/M 0.90
    }}}
    # dynamic-pricing sentinels under their own provider: -1/-1 -> blended -2.0,
    # and a genuinely FREE model (0.0/0.0 -> blended 0.0) under another provider
    # that IS a real cheaper candidate and must still be alerted.
    cat["switchprov"] = {"models": {
        "auto":       {"cost": {"input": -1, "output": -1}},
        "auto-beta":  {"cost": {"input": -1, "output": -1}},
    }}
    cat["freesrov"] = {"models": {
        "free-tiny": {"cost": {"input": 0.0, "output": 0.0}},
    }}
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc(beta_first=True)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (cat, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    st = json.loads(state_path.read_text(encoding="utf-8"))
    # no apply, no violation — exactly one real cheaper candidate surfaced, so
    # the correct rc is 2 (quality-alert only), proving the sentinel-exclusion
    # (rc is no longer forced to 1 by a fabricated price_changed).
    assert rc == 2
    alerted = [c["model"]
               for cands in st["unvetted_cheaper_candidates"].values() for c in cands]
    assert all("switchprov/" not in m for m in alerted), (
        "sentinel -1/-1 models must not be reported as unvetted cheaper candidates"
    )
    # anti-vacuity: a genuinely free model IS a cheaper candidate and must show —
    # pb >= 0 keeps sentinels out without silently dropping real zero-priced models
    assert any("freesrov/free-tiny" in m for m in alerted), (
        "a genuinely-free model must still be reported as an unvetted cheaper candidate"
    )


def test_scan_drops_specialty_junk_from_free_candidates(tmp_path, monkeypatch):
    """Free-tier candidate alerts must only carry USEFUL (flash-class, general-
    purpose) models: an audio/specialty free model (lyria, tts, image, ...) is
    junk for a text/code fleet and must be dropped from the alert, while a
    genuinely useful free model (gemma-4-31b-it:free) stays. Driven by the
    list's `free_tier_policy.junk_id_tokens` so the operator extends the junk
    set in config, not in code.
    """
    mod = load_scan()
    cat = {"fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},    # $/M 0.30
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},   # $/M 0.15 head
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},    # $/M 0.90
    }}}
    cat["google"] = {"models": {
        "gemma-4-31b-it:free": {"cost": {"input": 0.0, "output": 0.0}},   # useful free
    }}
    cat["lyriaprov"] = {"models": {
        "lyria-3-pro-preview": {"cost": {"input": 0.0, "output": 0.0}},   # audio junk
        "lyria-3-clip-preview": {"cost": {"input": 0.0, "output": 0.0}},  # audio junk
    }}
    doc = _list_doc(beta_first=True)
    doc["free_tier_policy"] = {
        "class": "flash",
        "junk_id_tokens": ["lyria", "audio", "music", "tts", "speech",
                           "voice", "image", "video", "embedding", "rerank",
                           "moderation", "dall-e", "flux"],
        "note": "id-based classification so it stays deterministic across the live catalog and the cache fallback",
    }
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(doc), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (cat, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    st = json.loads(state_path.read_text(encoding="utf-8"))
    # rc stays 2 (quality-alert only): the useful free model is still an alert
    assert rc == 2
    alerted = [c["model"]
               for cands in st["unvetted_cheaper_candidates"].values() for c in cands]
    assert any("google/gemma-4-31b-it:free" in m for m in alerted), (
        "a useful free model must remain a reported candidate"
    )
    assert all("lyriaprov/" not in m for m in alerted), (
        "audio/specialty free models must be dropped from the unvetted alert"
    )
    # the dropped junk is recorded in state, so it is visible — not silently gone
    assert any("lyria-3-pro-preview" in m for m in st.get("free_tier_junk_dropped", []))


def test_scan_free_tier_filter_is_opt_in(tmp_path, monkeypatch):
    """Without a `free_tier_policy` block the scan keeps today's behavior:
    every free model is a candidate. The filter must be an explicit config
    choice, not an implicit code default (a host that has not opted in must
    not silently stop seeing free candidates)."""
    mod = load_scan()
    cat = {"fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},
    }}}
    cat["lyriaprov"] = {"models": {
        "lyria-3-pro-preview": {"cost": {"input": 0.0, "output": 0.0}},
    }}
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc(beta_first=True)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (cat, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    st = json.loads(state_path.read_text(encoding="utf-8"))
    assert rc == 2
    alerted = [c["model"]
               for cands in st["unvetted_cheaper_candidates"].values() for c in cands]
    assert any("lyriaprov/lyria-3-pro-preview" in m for m in alerted), (
        "no free_tier_policy block -> free junk stays a candidate (opt-in filter)"
    )
    assert "free_tier_junk_dropped" not in st


# ── Unit contract: everything the scan EMITS is $/M ─────────────────────────
# Measured defect (2026-11-30, this host's daily run): per_m() was applied only to
# price_changed and the hard-cap test, so the violations list, the state file's
# `prices` block and the unvetted-candidate figures still carried the catalog's raw
# $/TOKEN numbers while being formatted with a "/M" label. The cron read
# "head ... ($0.000/M) not below baseline $0.000/M" as "the live price lookup
# failed" and refused to apply anything. The state file is worse than cosmetic: the
# cron's apply step copies state prices into config/router-models.json, which is
# $/M, so a verbatim copy would write 7e-08 for a $0.07/M model.


def _run_scan(tmp_path, monkeypatch, doc, catalog=None):
    mod = load_scan()
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(doc), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (catalog or SYNTH_CATALOG, "test"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))
    rc = mod.main(["--json"])
    return rc, json.loads(state_path.read_text(encoding="utf-8"))


def test_violation_message_reports_usd_per_m(tmp_path, monkeypatch):
    """The head/baseline violation must quote REAL $/M values.

    Fixture: beta is the baseline ($0.15/M) and alpha ($0.30/M) is the only pool
    member, so alpha is the head and sits above the baseline -> one violation. The
    message must carry 0.300 and 0.150 — the numbers the ceilings are computed from
    — never raw $/token values rounded to "$0.000/M".
    """
    doc = _list_doc(beta_first=True)
    doc["baseline"] = "openrouter:fakeprov/beta"
    doc["tiers"] = {"medium": {"coding": ["openrouter:fakeprov/alpha"]}}
    rc, st = _run_scan(tmp_path, monkeypatch, doc)

    assert rc == 3
    viol = " | ".join(st["violations"])
    assert "$0.300/M" in viol, f"head price must be quoted in $/M: {viol}"
    assert "baseline $0.150/M" in viol, f"baseline must be quoted in $/M: {viol}"
    assert "$0.000/M" not in viol, f"raw $/token leaked into a /M-labelled message: {viol}"


def test_hard_cap_message_reports_usd_per_m(tmp_path, monkeypatch):
    """The hard-cap violation quotes $/M — and exactly ONCE (no double scaling).

    delta is 0.000002 in + 0.000002 out $/token = $4.000/M, over the $3.00/M cap.
    A second scaling would read $4,000,000/M, so this pins the value, not just the
    phrase: the message must name $4.000/M against the $3.00/M cap.
    """
    cat = {"fakeprov": {"models": {
        "alpha": {"cost": {"input": 0.0000001, "output": 0.0000002}},
        "beta":  {"cost": {"input": 0.00000005, "output": 0.0000001}},
        "gamma": {"cost": {"input": 0.0000004, "output": 0.0000005}},
        "delta": {"cost": {"input": 0.000002, "output": 0.000002}},   # $4.0/M > $3.0 cap
    }}}
    doc = _list_doc(beta_first=True)
    doc["tiers"]["medium"]["coding"].append("openrouter:fakeprov/delta")
    rc, st = _run_scan(tmp_path, monkeypatch, doc, cat)

    assert rc == 3
    cap = [v for v in st["violations"] if "hard cap" in v]
    assert cap, f"expected the over-cap violation: {st['violations']}"
    assert "$4.000/M" in cap[0], f"cap violation must quote $/M: {cap[0]}"
    assert "$3.00/M" in cap[0], f"cap violation must quote the cap: {cap[0]}"
    assert "$0.000/M" not in cap[0], f"raw $/token leaked: {cap[0]}"


def test_state_prices_are_usd_per_m(tmp_path, monkeypatch):
    """The state file is the cron's apply SOURCE, so its prices must be $/M.

    config/router-models.json (and every ceiling/cap derived from it) is $/M, and
    the daily cron's STEP 1 copies these values straight in — a raw $/token state
    file would make every routed model read as free.

    The values asserted below are produced by the module's ONE conversion point:
    price_for() (which applies per_m() to the catalog's $/token) -> prices_new ->
    state["prices"]. SYNTH_CATALOG is deliberately in the feed's $/token form, so an
    unconverted state would read 1e-07/2e-07 here instead of 0.1/0.2. The captured
    run that shows the same relationship against the LIVE catalog (pre-fix
    7.5e-08/3e-07 -> post-fix 0.075/0.3, x1e6) is committed at
    docs/evidence/model-market-scan-units-2026-11-30.txt, claim: "post-fix state
    prices are exactly the pre-fix $/token values x1e6 (same run, same list)".
    """
    rc, st = _run_scan(tmp_path, monkeypatch, _list_doc(beta_first=True))

    assert st["prices"]["openrouter:fakeprov/alpha"] == {"in": 0.1, "out": 0.2}
    assert st["prices"]["openrouter:fakeprov/beta"] == {"in": 0.05, "out": 0.1}
    assert st["price_unit"] == "usd_per_million"


def test_unvetted_candidate_reports_usd_per_m(tmp_path, monkeypatch):
    """Unvetted-candidate figures are $/M: zeta (1e-08/1e-08 $/token) is $0.01 in +
    $0.01 out = $0.02/M blended against a $0.15/M head, so blended/in/out read
    0.02/0.01/0.01 and the gap to the head is 0.13 — a raw leak prints 2e-08.
    """
    rc, st = _run_scan(tmp_path, monkeypatch, _list_doc(beta_first=True))

    cands = [c for cs in st["unvetted_cheaper_candidates"].values() for c in cs]
    zeta = [c for c in cands if c["model"] == "fakeprov/zeta"]
    assert zeta, f"zeta must be reported as an unvetted cheaper candidate: {cands}"
    assert zeta[0]["in"] == 0.01 and zeta[0]["out"] == 0.01, zeta[0]
    assert zeta[0]["blended"] == 0.02, zeta[0]
    assert zeta[0]["vs_head_usd"] == 0.13, zeta[0]


# ── Price basis: every priced model comes from its CHEAPEST AVAILABLE endpoint ─
# The /models feed's top-level price is a REPRESENTATIVE value that swings between
# upstreams (measured 2026-11-30: gpt-oss-20b read $0.075/$0.300 = Groq's endpoint
# while the same model serves at $0.017/$0.085 on Darkbloom — a $0.375/M vs
# $0.102/M blended difference). Ceiling checks on that number fire on an artifact.
# The /endpoints feed is the real price: the min-blended (input+output) endpoint's
# own pair. The top-level value is kept ONLY as a marked fallback
# (state["price_basis"] == "top_level_fallback") when the endpoint feed fails or
# when the offline cache is used. The unvetted-candidate scan (live catalog sweep,
# alert-only figures) still screens on the top-level price by design.

# Live feed shape: {"data": {"id": "provider/model", "endpoints": [
#   {"pricing": {"prompt": "0.000000017", "completion": "0.000000085", ...}}, ...]}}
# pricing values are STRINGS; a dynamic-pricing sentinel is -1/-1; free is 0/0.
ENDPOINTS_FEED = {
    "data": {
        "id": "fakeprov/alpha",
        "endpoints": [
            {"pricing": {"prompt": "0.000001", "completion": "0.000002"}},        # blended 3e-6
            {"pricing": {"prompt": "0.000000017", "completion": "0.000000085"}},  # blended 1.02e-7 <- min
            {"pricing": {"prompt": "0.00000005", "completion": "0.0000001"}},     # blended 1.5e-7
        ],
    }
}


def test_endpoint_min_parser_real_feed_shape():
    mod = load_scan()
    got, filtered_all = mod._endpoint_min_from_payload(ENDPOINTS_FEED)
    # the min-BLENDED endpoint's OWN pair (Darkbloom 0.017/0.085), not per-axis minima
    assert got == {"input": 1.7e-08, "output": 8.5e-08}
    assert filtered_all is False  # no allowed-provider filter supplied -> nothing filtered


def test_endpoint_min_parser_skips_dynamic_pricing_sentinels():
    mod = load_scan()
    feed = {"data": {"id": "x/y", "endpoints": [
        {"pricing": {"prompt": -1, "completion": -1}},
        {"pricing": {"prompt": "0.0000001", "completion": "0.0000002"}},
    ]}}
    got, filtered_all = mod._endpoint_min_from_payload(feed)
    assert got == {"input": 1e-07, "output": 2e-07}
    assert filtered_all is False
    # only sentinels -> (None, False): the caller falls back (top-level price) / reports missing
    only = {"data": {"id": "x/y", "endpoints": [{"pricing": {"prompt": -1, "completion": -1}}]}}
    assert mod._endpoint_min_from_payload(only) == (None, False)


def test_endpoint_min_parser_keeps_genuinely_free_endpoint():
    mod = load_scan()
    feed = {"data": {"id": "x/y", "endpoints": [{"pricing": {"prompt": "0", "completion": "0"}}]}}
    assert mod._endpoint_min_from_payload(feed) == ({"input": 0.0, "output": 0.0}, False)


def test_endpoint_min_parser_malformed_is_none():
    mod = load_scan()
    assert mod._endpoint_min_from_payload(None) == (None, False)
    assert mod._endpoint_min_from_payload({"data": {"id": "x/y"}}) == (None, False)
    assert mod._endpoint_min_from_payload(
        {"data": {"id": "x/y", "endpoints": [{"pricing": {"prompt": "nan", "completion": "x"}}]}}
    ) == (None, False)


def test_endpoint_min_parser_filters_to_allowed_providers():
    """PROVIDER FILTER (the cost guard's basis): with `allowed` given, an
    endpoint whose provider is not on the list is skipped. All-filtered =
    (None, True) -> the caller records 'no_allowed_endpoint' (unroutable on
    this key), never a price from a filtered upstream."""
    mod = load_scan()
    feed = {"data": {"id": "x/y", "endpoints": [
        {"pricing": {"prompt": "0.0000005", "completion": "0.0000005"}, "provider_name": "azure"},
        {"pricing": {"prompt": "0.0000001", "completion": "0.0000001"}, "provider_name": "Amazon Bedrock"},
    ]}}
    # cheapest is Amazon Bedrock; with azure allowed it must be skipped and
    # the azure pair returned
    got, filtered_all = mod._endpoint_min_from_payload(feed, allowed=["azure"])
    assert got == {"input": 5e-07, "output": 5e-07}
    assert filtered_all is False
    # case/space-insensitive matching: 'amazon bedrock' matches 'amazonbedrock'
    got2, _ = mod._endpoint_min_from_payload(feed, allowed=["amazonbedrock"])
    assert got2 == {"input": 1e-07, "output": 1e-07}
    # every endpoint filtered -> (None, True)
    got3, filtered3 = mod._endpoint_min_from_payload(feed, allowed=["groq"])
    assert got3 is None
    assert filtered3 is True


def test_enrich_endpoints_stores_min_pair_and_basis(monkeypatch):
    mod = load_scan()
    cat = {"fakeprov": {"models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}}}}}
    monkeypatch.setattr(mod, "endpoint_min_price",
                        lambda mid, allowed=None: ({"input": 1.7e-08, "output": 8.5e-08}, "ok"))
    out, basis, fails = mod.enrich_endpoints(cat, ["openrouter:fakeprov/alpha", "openrouter:fakeprov/beta"],
                                             allowed=["fakeprov"])
    assert fails == 0
    assert basis == {"openrouter:fakeprov/alpha": "endpoints",
                     "openrouter:fakeprov/beta": "endpoints"}
    assert out["fakeprov"]["endpoints"]["alpha"]["cost"] == {"input": 1.7e-08, "output": 8.5e-08}


def test_enrich_endpoints_failure_falls_back_marked(monkeypatch):
    mod = load_scan()
    cat = {"fakeprov": {"models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}}}}}
    monkeypatch.setattr(mod, "endpoint_min_price",
                        lambda mid, allowed=None: (None, "no_valid_endpoint"))
    out, basis, fails = mod.enrich_endpoints(cat, ["openrouter:fakeprov/alpha"])
    assert fails == 1
    assert basis == {"openrouter:fakeprov/alpha": "top_level_fallback"}
    assert "endpoints" not in out["fakeprov"]  # price_for then uses the top-level price


def test_enrich_endpoints_marks_no_allowed_endpoint(monkeypatch):
    """A feed whose endpoints exist but are ALL outside provider_inclusions
    must record 'no_allowed_endpoint' — never 'top_level_fallback', so the
    caller drops the model instead of pricing it from a filtered upstream."""
    mod = load_scan()
    cat = {"fakeprov": {"models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}}}}}
    monkeypatch.setattr(mod, "endpoint_min_price",
                        lambda mid, allowed=None: (None, "no_allowed_endpoint"))
    out, basis, fails = mod.enrich_endpoints(cat, ["openrouter:fakeprov/alpha"], allowed=["azure"])
    assert fails == 1
    assert basis == {"openrouter:fakeprov/alpha": "no_allowed_endpoint"}


def test_price_for_prefers_endpoint_over_top_level():
    mod = load_scan()
    cat = {
        "fakeprov": {
            "models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}}},     # $/M 0.30
            "endpoints": {"alpha": {"cost": {"input": 1.7e-08, "output": 8.5e-08}}},  # $/M 0.102
        }
    }
    assert mod.price_for(cat, "openrouter:fakeprov/alpha") == {"in": 0.017, "out": 0.085}


def test_price_source_reports_basis():
    mod = load_scan()
    cat = {
        "fakeprov": {
            "models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}},
                       "beta": {"cost": {"input": 5e-8, "output": 1e-7}}},
            "endpoints": {"alpha": {"cost": {"input": 1.7e-08, "output": 8.5e-08}}},
        }
    }
    assert mod.price_source(cat, "openrouter:fakeprov/alpha") == "endpoints"
    assert mod.price_source(cat, "openrouter:fakeprov/beta") == "top_level_fallback"
    assert mod.price_source(cat, "openrouter:missing/nope") == ""


def test_state_records_price_basis_live(tmp_path, monkeypatch):
    """A live-catalog run (src == 'live') enriches priced models from /endpoints and
    records the per-model basis in the state file; alpha's endpoint price wins over
    its top-level price and flows into prices AND the price_changed comparison."""
    mod = load_scan()
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc(beta_first=True)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    cat = {
        "fakeprov": {
            "models": {"alpha": {"cost": {"input": 1e-7, "output": 2e-7}},
                       "beta": {"cost": {"input": 5e-8, "output": 1e-7}},
                       "gamma": {"cost": {"input": 4e-7, "output": 5e-7}}},
        }
    }
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (cat, "live"))
    monkeypatch.setattr(mod, "endpoint_min_price",
                        lambda mid, allowed=None: ({"input": 1.7e-08, "output": 8.5e-08}, "ok")
                        if mid == "fakeprov/alpha" else (None, "no_valid_endpoint"))
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))

    rc = mod.main(["--json"])
    assert rc == 1  # alpha cheaper via its endpoint -> price changed -> apply pending
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["price_basis"]["openrouter:fakeprov/alpha"] == "endpoints"
    assert state["price_basis"]["openrouter:fakeprov/beta"] == "top_level_fallback"
    assert state["prices"]["openrouter:fakeprov/alpha"] == {"in": 0.017, "out": 0.085}


def test_state_records_price_basis_cache_fallback(tmp_path, monkeypatch):
    """A cache-fallback run has no endpoint feeds: every priced model is honestly
    marked top_level_fallback, and the run still works offline."""
    rc, st = _run_scan(tmp_path, monkeypatch, _list_doc(beta_first=True))
    assert rc == 2  # unchanged behavior for the offline path: alert only, no apply pending
    assert st["price_basis"]["openrouter:fakeprov/alpha"] == "top_level_fallback"
    assert st["prices"]["openrouter:fakeprov/alpha"] == {"in": 0.1, "out": 0.2}


def _list_doc_with_unroutable(parked=True):
    """A list whose `delta` has no endpoint on an allowed provider. `parked=True`
    keeps it in `rejected` (policy-parked, NOT routed); `parked=False` puts it in a
    live pool so the list genuinely routes a model this key cannot reach."""
    doc = _list_doc(beta_first=True)
    if parked:
        doc["rejected"] = {"openrouter:fakeprov/delta": {"reason": "policy-parked"}}
    else:
        doc["tiers"]["medium"]["coding"] = [
            "openrouter:fakeprov/delta",
            "openrouter:fakeprov/beta",
            "openrouter:fakeprov/alpha",
        ]
    return doc


def _run_unroutable(tmp_path, monkeypatch, parked):
    mod = load_scan()
    list_path = tmp_path / "router-models.json"
    list_path.write_text(json.dumps(_list_doc_with_unroutable(parked)), encoding="utf-8")
    state_path = tmp_path / "state.json"
    cat = {
        "fakeprov": {
            "models": {
                "alpha": {"cost": {"input": 1e-7, "output": 2e-7}},
                "beta": {"cost": {"input": 5e-8, "output": 1e-7}},
                "gamma": {"cost": {"input": 4e-7, "output": 5e-7}},
                "delta": {"cost": {"input": 1e-7, "output": 1e-7}},
            },
        }
    }
    monkeypatch.setattr(mod, "default_list", lambda: list_path)
    monkeypatch.setattr(mod, "get_catalog", lambda: (cat, "live"))
    # Each model keeps its own catalog pair (so nothing reads as a price move and
    # no head trips the baseline rule); ONLY delta is unroutable, which is the
    # condition under test.
    pairs = {"fakeprov/alpha": {"input": 1e-7, "output": 2e-7},
             "fakeprov/beta": {"input": 5e-8, "output": 1e-7},
             "fakeprov/gamma": {"input": 4e-7, "output": 5e-7}}

    def fake_endpoint_min(mid, allowed=None):
        if mid == "fakeprov/delta":
            return (None, "no_allowed_endpoint")
        return (pairs[mid], "ok")

    monkeypatch.setattr(mod, "endpoint_min_price", fake_endpoint_min)
    monkeypatch.setattr(mod, "STATE_PATH", str(state_path))
    rc = mod.main(["--json"])
    return rc, json.loads(state_path.read_text(encoding="utf-8"))


def test_parked_unroutable_model_is_recorded_not_a_violation(tmp_path, monkeypatch):
    """SCOPE of the no-allowed-endpoint gate. A model parked in `rejected` (or
    `candidates`) is not routed BY DESIGN, so "not routable on this key" is its
    expected state and must NOT gate the run: the remedy the violation message
    asks for ("remove it from pools") is already applied. Gating on it wedged
    rc=3 on every run for a condition nobody could clear, which silently stopped
    the daily apply for every model (2026-12-03/04: the eight models the provider
    audit parked). It must still be RECORDED for the operator."""
    rc, st = _run_unroutable(tmp_path, monkeypatch, parked=True)
    assert rc != 3, "a policy-parked model must not fail the run closed"
    assert st["violations"] == []
    assert "openrouter:fakeprov/delta" in st["no_allowed_endpoint_models"]


def test_routed_unroutable_model_still_fails_closed(tmp_path, monkeypatch):
    """The gate must keep its teeth: a model the list actually ROUTES but which
    has no endpoint on an allowed provider is unservable, so the run fails closed
    (rc=3) and names it. Otherwise the daily apply would write a pool head that
    404s on every turn."""
    rc, st = _run_unroutable(tmp_path, monkeypatch, parked=False)
    assert rc == 3
    assert any("fakeprov/delta" in v and "no endpoint on an included provider" in v
               for v in st["violations"])
