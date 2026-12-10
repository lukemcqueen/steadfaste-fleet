"""review_calls ledger — every reviewer model call records the provider's usage.

The fleet review-cost figure was modeled (~20K in / 4K out per review) because
blob_reviews stores no token counts. This pins the fix: a per-call ledger
table, written at BOTH reviewer call sites from the `usage` the API response
already carries. Ledger-accurate cost = sum(review_calls) x live prices.

The ledger is telemetry, not enforcement: a write failure must never fail the
review (enforcement-change-safety Rule 1 — the review refusal/skip logic is
untouched). A retry is a NEW spend and gets a NEW row; review_id is uuid4,
collision protection only.

Both modules are loaded by spec (dash-free alias) like the sibling
test_reviewer_tier_wiring.py; the HTTP layer is stubbed at urlopen, the
module's LOOP_DB is redirected to a throwaway temp DB.
"""

import io
import importlib.util
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
MCP = REPO / "mcp-servers" / "loop-gov-mcp.py"
ADV = REPO / "ops" / "scripts" / "orch-bus" / "adversarial-review.py"

# fleet_lib is imported BY PATH from the repo, exactly as the consumers bootstrap it,
# so this file's helper tests do not depend on which recorder fixture ran first.
sys.path.insert(0, str(REPO / "ops" / "scripts"))

USAGE = {
    "prompt_tokens": 3456,
    "completion_tokens": 789,
    "completion_tokens_details": {"reasoning_tokens": 200},
}


class _FakeResp:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeUrlopen:
    def __init__(self, payload: dict):
        self._payload = payload

    def __call__(self, req, timeout=None):
        return _FakeResp(self._payload)


def _load(path: Path, alias: str):
    spec = importlib.util.spec_from_file_location(alias, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def gov(tmp_path, monkeypatch):
    mod = _load(MCP, "ledger_gov")
    monkeypatch.setattr(mod, "LOOP_DB", tmp_path / "loop-governance.db")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "llm")
    return mod


@pytest.fixture()
def adv(tmp_path, monkeypatch):
    mod = _load(ADV, "ledger_adv")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    return mod, tmp_path / "loop-governance.db"


def _ok_payload(content='{"verdict": "CLEAN", "findings": [], "summary": "stub"}', usage=USAGE):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": usage}


def _empty_payload(usage=USAGE):
    return {"choices": [{"message": {"content": None}, "finish_reason": "length"}], "usage": usage}


def _rows(db_path: Path) -> list[tuple]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return con.execute("SELECT review_id, source, reviewer_model, prompt_tokens,"
                           " completion_tokens, reasoning_tokens,"
                           " estimated_cost_usd, price_snapshot FROM review_calls"
                           " ORDER BY ts").fetchall()
    finally:
        con.close()


# ── 1. loop-gov writes a close row with the usage it received ──

def test_loop_gov_records_usage_row(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    text = gov._call_reviewer_llm("prompt")
    assert "CLEAN" in text
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 1
    rid, source, model, pt, ct, rt, cost, snap = rows[0]
    assert source == "close"
    assert pt == 3456 and ct == 789 and rt == 200


# ── 2. adversarial-review writes a plan row ──

def test_adversarial_review_records_plan_row(adv, monkeypatch):
    mod, db = adv
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    text = mod._call_model("prompt", db_path=str(db))
    assert "CLEAN" in text
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0][1] == "plan"
    assert rows[0][3] == 3456 and rows[0][4] == 789


# ── 3. ledger write failure never fails the review ──

def test_ledger_failure_does_not_fail_the_review(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))

    def _boom_db():
        raise sqlite3.Error("ledger full")

    # The REAL _record_review_call must swallow a failing store: stub the
    # connection factory (the seam the function's own try/except guards), not
    # the whole function (which would bypass the protection being tested).
    monkeypatch.setattr(gov, "_db", _boom_db)
    text = gov._call_reviewer_llm("prompt")
    assert "CLEAN" in text  # the review still succeeded


# ── 4. two calls, same material → two rows (a retry is a new spend) ──

def test_two_calls_two_rows(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    gov._call_reviewer_llm("same material")
    gov._call_reviewer_llm("same material")
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 2
    assert rows[0][0] != rows[1][0]  # distinct review_id
    assert rows[0][3] == rows[1][3] == 3456  # same tokens, two spends


# ── 5. missing usage → row still written, NULL tokens ──

def test_missing_usage_writes_row_with_nulls(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        _FakeUrlopen({"choices": [{"message": {"content": "ok"},
                                                   "finish_reason": "stop"}]}))
    text = gov._call_reviewer_llm("prompt")
    assert text == "ok"
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 1
    assert rows[0][3] is None and rows[0][4] is None


# ── 6. empty-content/refused path writes the row, then still raises ──

def test_refused_path_records_then_raises(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_empty_payload()))
    with pytest.raises(RuntimeError, match="NO usable content"):
        gov._call_reviewer_llm("prompt")
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 1          # the expensive no-verdict spend IS measured
    assert rows[0][1] == "close"
    assert rows[0][3] == 3456


# ── 6b. schema/migration failure never stops the recorder ──

def test_schema_migration_failure_does_not_fail_the_review(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))

    # The cost columns are ADDED by a guarded ALTER on an existing DB. If that
    # ALTER cannot run (locked DB, unwritable file), the recorder's INSERT names
    # columns that do not exist. Telemetry is still not enforcement: the review
    # must complete and lose the ROW, never the verdict.
    def _boom(conn):
        raise sqlite3.Error("database is locked")

    monkeypatch.setattr(gov, "_ensure_schema", _boom)
    assert "CLEAN" in gov._call_reviewer_llm("prompt")


# ── 6c. the LOWER-BOUND contract survives into the recorded row ──

def test_ambiguous_reasoning_shape_is_labelled_in_the_recorded_row(gov, monkeypatch,
                                                                 tmp_path):
    import fleet_lib.models as fm

    # reasoning(200) < completion(789) fits BOTH accounting shapes, so the cost is
    # a lower bound. That uncertainty has to reach the ROW: a report summing
    # estimated_cost_usd must be able to exclude or flag these rows instead of
    # presenting a floor as actual spend.
    model = fm.get_reviewer_model()
    table = {"prices": {f"openrouter:{model}": {"in": 2.0, "out": 4.0,
                                                "cache_read": 0.5}},
             "derivation": {"price_refresh_note_2026-01-02": "fixture"}}
    tbl = tmp_path / "router-models.json"
    tbl.write_text(json.dumps(table))
    monkeypatch.setattr(fm, "_FLEET_ROUTER_MODELS", str(tbl))

    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    gov._call_reviewer_llm("prompt")
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 1
    cost, snap = rows[0][6], rows[0][7]
    assert cost is not None and cost > 0
    assert "out=enveloped(lower-bill-assumed)" in snap


# ── 6d. a legacy table still records the TOKENS (never a lost row) ──

def test_legacy_schema_falls_back_to_a_token_only_row(gov, monkeypatch):
    import sqlite3 as sq

    # Meet the OLD shape: pre-cost-column table, migration disabled. Naming a
    # missing column would fail the whole INSERT and lose the tokens too, so the
    # recorder must degrade to the legacy column list rather than write nothing.
    con = sq.connect(str(gov.LOOP_DB))
    con.execute("CREATE TABLE review_calls (review_id TEXT PRIMARY KEY,"
                " source TEXT NOT NULL, reviewer_model TEXT NOT NULL,"
                " reviewer_id TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,"
                " reasoning_tokens INTEGER, ts TEXT NOT NULL)")
    # A realistic degraded DB: task_events exists (an older schema carried it)
    # while the cost columns never landed. The recorder must not need the columns
    # to keep recording, and must say so where operators look.
    con.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " timestamp TEXT NOT NULL DEFAULT (datetime('now')),"
                " task_id TEXT NOT NULL, agent TEXT, event_type TEXT NOT NULL,"
                " from_state TEXT, to_state TEXT, detail TEXT)")
    con.commit()
    con.close()
    monkeypatch.setattr(gov, "_ensure_schema", lambda conn: None)
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))

    assert "CLEAN" in gov._call_reviewer_llm("prompt")
    con = sq.connect(str(gov.LOOP_DB))
    row = con.execute("SELECT source, prompt_tokens, completion_tokens, reasoning_tokens"
                      " FROM review_calls").fetchone()
    event = con.execute("SELECT agent, event_type FROM task_events"
                        " WHERE task_id='telemetry'").fetchone()
    con.close()
    assert row == ("close", 3456, 789, 200)
    # the degradation must be OPERATOR-VISIBLE, not a log line: an event row lands
    # where the task board / dashboards already look.
    assert event == ("loop-gov", "telemetry-degraded")


def test_estimator_failure_never_loses_the_row(gov, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))

    # The estimator is our code and is designed never to raise, but a future
    # change must not be able to take the review down with it: a raising
    # estimator records the row WITHOUT a cost, and the review still completes.
    def _boom(*a, **k):
        raise RuntimeError("estimator exploded")

    monkeypatch.setattr(gov, "estimate_review_cost", _boom)
    monkeypatch.setattr(gov, "review_price_snapshot", _boom)
    assert "CLEAN" in gov._call_reviewer_llm("prompt")
    rows = _rows(gov.LOOP_DB)
    assert len(rows) == 1
    # cost NULL and the snapshot says WHY (never '' = priced-at-zero ambiguity)
    assert rows[0][6] is None and rows[0][7].startswith("estimator-error:")
    # ... and the degradation lands in task_events, not just a log line.
    con = sqlite3.connect(str(gov.LOOP_DB))
    ev = con.execute("SELECT event_type, detail FROM task_events"
                     " WHERE task_id='telemetry'").fetchone()
    con.close()
    assert ev is not None and ev[0] == "telemetry-degraded"
    assert "review_cost_estimation" in ev[1]


def test_sweep_recorder_estimator_failure_still_records_the_row(adv, monkeypatch):
    mod, db = adv
    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))

    def _boom(*a, **k):
        raise RuntimeError("estimator exploded")

    monkeypatch.setattr(mod, "estimate_review_cost", _boom)
    monkeypatch.setattr(mod, "review_price_snapshot", _boom)
    assert "CLEAN" in mod._call_model("prompt", db_path=str(db))
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0][6] is None and rows[0][7].startswith("estimator-error:")


def test_recorder_imports_resolve_at_runtime():
    import fleet_lib.models as fm

    # The recorders import these symbols BY NAME; a missing one is an ImportError
    # that breaks the server at next start, not a review-time issue. Pin that the
    # names exist and are the right kind here, in the same process the recorders
    # will run in.
    for name in ("REVIEWER_MODEL_DEFAULT", "estimate_review_cost",
                 "get_reviewer_default", "get_reviewer_model", "review_price_snapshot"):
        assert hasattr(fm, name), f"fleet_lib.models has no {name}"
    assert callable(fm.estimate_review_cost) and callable(fm.review_price_snapshot)
    assert isinstance(fm.REVIEWER_MODEL_DEFAULT, str)


# ── 7. cost columns: price comes from the FLEET price table, never a copy ──

# A synthetic table standing in for config/router-models.json. LITERAL rates on
# purpose: the assertions below are hand-computed from them, so the test fails if
# the helper starts reading somewhere else or silently rescales.
PRICE_TABLE = {
    "prices": {
        "openrouter:test/priced-model": {"in": 2.0, "out": 4.0, "cache_read": 0.5},
    },
    # a deprecated model that the fleet still prices but no longer routes — the
    # fail-closed reviewer constant lives HERE, so it must still be costable.
    "rejected": {
        "openrouter:test/rejected-model": {"in_usd_per_m": 1.0, "out_usd_per_m": 3.0},
    },
    "derivation": {"price_refresh_note_2026-01-02": "refreshed by the daily scan"},
}

# prompt 500k of which 200k is cache-read; completion 100k; reasoning 0.
COST_USAGE = {
    "prompt_tokens": 500_000,
    "prompt_tokens_details": {"cache_read_tokens": 200_000},
    "completion_tokens": 100_000,
    "completion_tokens_details": {"reasoning_tokens": 0},
}


@pytest.fixture()
def price_table(tmp_path):
    p = tmp_path / "router-models.json"
    p.write_text(json.dumps(PRICE_TABLE))
    return p


def test_price_snapshot_is_a_stable_parseable_shape(price_table):
    import re

    import fleet_lib.models as m

    # The snapshot is a HUMAN string, not JSON, and must stay parseable: the
    # revision, the three rates, and (with usage) the shape label. A test pins
    # the shape so a future edit cannot silently reshuffle what a row means.
    snap = m.review_price_snapshot("test/priced-model", str(price_table))
    assert re.fullmatch(r"router-models\.json/[\w.-]+ in=[\d.]+ out=[\d.]+ cr=[\d.]+",
                        snap), snap
    with_usage = m.review_price_snapshot("test/priced-model", str(price_table),
                                         usage=COST_USAGE)
    assert with_usage.startswith(snap + " out=")


def test_estimate_review_cost_reads_the_fleet_price_table(price_table):
    import fleet_lib.models as m

    # 300k miss x $2/M + 200k cache x $0.5/M + 100k out x $4/M
    #   = 0.6 + 0.1 + 0.4 = 1.1
    assert m.estimate_review_cost("test/priced-model", COST_USAGE,
                                  router_models_path=str(price_table)) == 1.1


def test_estimate_review_cost_prices_a_rejected_but_routed_nowhere_model(price_table):
    import fleet_lib.models as m

    # 500k in x $1/M + 100k out x $3/M = 0.5 + 0.3 (this entry carries no cache
    # rate, so cache-read falls back to the input rate and the split cannot change
    # the total — the point is that a NON-ROUTED model still prices).
    assert m.estimate_review_cost("test/rejected-model", COST_USAGE,
                                  router_models_path=str(price_table)) == 0.8


def test_estimate_review_cost_bills_reasoning_as_output(price_table):
    import fleet_lib.models as m

    # The live ledger records reasoning_tokens DISJOINT from completion_tokens
    # (measured: openai/gpt-6-luna 10,972 completion vs 261,672 reasoning), so a
    # reasoning-only reply is a real output spend, not a rounding error.
    usage = {"prompt_tokens": 0, "completion_tokens": 0,
             "completion_tokens_details": {"reasoning_tokens": 250_000}}
    assert m.estimate_review_cost("test/priced-model", usage,
                                  router_models_path=str(price_table)) == 1.0


def test_estimate_review_cost_does_not_double_count_enveloped_reasoning(price_table):
    import fleet_lib.models as m

    # The OTHER shape in the wild: reasoning_tokens is a detail OF completion_tokens
    # (the OpenRouter default envelope). Billing both would charge the thinking
    # twice; only completion is billable here. reasoning(40k) < completion(100k) is
    # exactly the pair the disjoint shape can never produce, so this is the case
    # that separates the two shapes.
    #   100k out x $4/M = 0.4   (a double-count would read 0.56)
    usage = {"prompt_tokens": 0, "completion_tokens": 100_000,
             "completion_tokens_details": {"reasoning_tokens": 40_000}}
    assert m.estimate_review_cost("test/priced-model", usage,
                                  router_models_path=str(price_table)) == 0.4


def test_estimate_review_cost_refuses_negative_token_counts(price_table):
    import fleet_lib.models as m

    # A negative count is malformed usage, not free (or credited) work. Pricing it
    # would write a CREDIT into the fleet's bill, so refuse the row instead.
    for bad in ({"prompt_tokens": -1, "completion_tokens": 10},
                {"prompt_tokens": 10, "completion_tokens": -1},
                {"prompt_tokens": 10, "completion_tokens": 1,
                 "prompt_tokens_details": {"cache_read_tokens": -5}}):
        assert m.estimate_review_cost("test/priced-model", bad,
                                      router_models_path=str(price_table)) is None


def test_estimate_review_cost_refuses_non_numeric_usage(price_table):
    import fleet_lib.models as m

    for bad in ({"prompt_tokens": "many", "completion_tokens": 10},
                {"prompt_tokens": ["500"], "completion_tokens": 10}):
        assert m.estimate_review_cost("test/priced-model", bad,
                                      router_models_path=str(price_table)) is None


def test_estimate_review_cost_refuses_missing_required_counts(price_table):
    import fleet_lib.models as m

    # No completion count is not "free output": the row cannot be priced at all.
    assert m.estimate_review_cost("test/priced-model", {"prompt_tokens": 100},
                                  router_models_path=str(price_table)) is None
    assert m.estimate_review_cost("test/priced-model", {"completion_tokens": 100},
                                  router_models_path=str(price_table)) is None


def test_estimate_review_cost_refuses_fractional_counts(price_table):
    import fleet_lib.models as m

    # 1.5 tokens is a usage blob nobody produced; truncating it would invent a
    # plausible-looking price for malformed telemetry.
    assert m.estimate_review_cost("test/priced-model",
                                  {"prompt_tokens": 100, "completion_tokens": 1.5},
                                  router_models_path=str(price_table)) is None


def test_estimate_review_cost_refuses_a_broken_rate_table(tmp_path):
    import fleet_lib.models as m

    # A string, negative, NaN or missing rate is a broken TABLE, not a cheap
    # model. Every shape must land on NULL rather than a number nobody can
    # justify (the alternative is a fleet cost report built on a typo).
    for bad_rates in ({"in": "2.0", "out": 4.0},
                      {"in": -2.0, "out": 4.0},
                      {"in": float("nan"), "out": 4.0},
                      {"in": float("inf"), "out": 4.0},
                      {"out": 4.0}):
        p = tmp_path / "router-models.json"
        p.write_text(json.dumps({"prices": {"openrouter:test/priced-model": bad_rates}}))
        assert m.estimate_review_cost("test/priced-model", COST_USAGE,
                                      router_models_path=str(p)) is None, bad_rates


def test_price_snapshot_labels_the_output_shape_it_assumed(price_table):
    import fleet_lib.models as m

    # The assumption behind a billable-output choice must be visible ON THE ROW:
    # an ambiguous reasoning split is priced conservatively AND labelled, so a
    # later reader can find every row that may under-report.
    ambiguous = {"prompt_tokens": 0, "completion_tokens": 100_000,
                 "completion_tokens_details": {"reasoning_tokens": 40_000}}
    disjoint = {"prompt_tokens": 0, "completion_tokens": 800,
                "completion_tokens_details": {"reasoning_tokens": 6_000}}
    assert (m.review_price_snapshot("test/priced-model", str(price_table),
                                    usage=ambiguous)
            .endswith("out=enveloped(lower-bill-assumed)"))
    assert (m.review_price_snapshot("test/priced-model", str(price_table),
                                    usage=disjoint).endswith("out=disjoint"))


def test_estimate_review_cost_is_none_when_the_model_is_unpriced(price_table):
    import fleet_lib.models as m

    # NEVER 0: an unpriced model is unknown, and a fabricated zero would read as
    # "this review was free" in every downstream total.
    assert m.estimate_review_cost("test/not-in-the-table", COST_USAGE,
                                  router_models_path=str(price_table)) is None


def test_estimate_review_cost_is_none_without_usage(price_table):
    import fleet_lib.models as m

    assert m.estimate_review_cost("test/priced-model", None,
                                  router_models_path=str(price_table)) is None


def test_price_snapshot_names_the_table_revision_and_its_rates(price_table):
    import fleet_lib.models as m

    snap = m.review_price_snapshot("test/priced-model",
                                   router_models_path=str(price_table))
    assert "2026-01-02" in snap          # WHICH revision of the table
    assert "in=2.0" in snap and "out=4.0" in snap and "cr=0.5" in snap
    assert m.review_price_snapshot("test/not-in-the-table",
                                   router_models_path=str(price_table)) == ""


def test_both_recorders_write_cost_and_snapshot(gov, adv, monkeypatch, tmp_path):
    """Both call sites carry the SAME two columns — a ledger that prices one
    surface and not the other silently halves the measured spend. The price table
    is injected so this test does not depend on which model routing happens to
    pick on the host running it."""
    import fleet_lib.models as m

    model = gov._reviewer_model()
    table = {"prices": {f"openrouter:{model}":
                        {"in": 1.0, "out": 2.0, "cache_read": 0.1}},
             "derivation": {"price_refresh_note_2026-01-02": "fixture"}}
    p = tmp_path / "table.json"
    p.write_text(json.dumps(table))
    monkeypatch.setattr(m, "_FLEET_ROUTER_MODELS", str(p))

    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    gov._call_reviewer_llm("prompt")
    row = _rows(gov.LOOP_DB)[0]
    assert row[6] is not None and row[7]        # cost + snapshot present
    assert isinstance(row[6], float) and row[6] > 0
    assert "2026-01-02" in row[7]

    mod, db = adv
    mod._call_model("prompt", db_path=str(db))
    arow = _rows(db)[0]
    assert arow[6] is not None and arow[7]
    assert arow[6] == row[6]                    # same usage, same rates, same price


def test_legacy_table_is_migrated_in_place(gov, monkeypatch):
    """An existing host DB predates the cost columns. The recorder must ADD
    them (guarded by PRAGMA table_info) and keep the rows already there."""
    import sqlite3 as sq

    gov.LOOP_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sq.connect(str(gov.LOOP_DB))
    con.execute("CREATE TABLE review_calls (review_id TEXT PRIMARY KEY,"
                " source TEXT NOT NULL, reviewer_model TEXT NOT NULL,"
                " reviewer_id TEXT, prompt_tokens INTEGER,"
                " completion_tokens INTEGER, reasoning_tokens INTEGER,"
                " ts TEXT NOT NULL)")
    con.execute("INSERT INTO review_calls VALUES"
                " ('legacy','close','m',NULL,10,20,5,'2026-01-01T00:00:00+00:00')")
    con.commit()
    con.close()

    monkeypatch.setattr(urllib.request, "urlopen", _FakeUrlopen(_ok_payload()))
    gov._call_reviewer_llm("prompt")

    con = sq.connect(str(gov.LOOP_DB))
    cols = {r[1] for r in con.execute("PRAGMA table_info(review_calls)")}
    legacy = con.execute("SELECT prompt_tokens, estimated_cost_usd, price_snapshot"
                         " FROM review_calls WHERE review_id='legacy'").fetchone()
    total = con.execute("SELECT COUNT(*) FROM review_calls").fetchone()[0]
    con.close()
    assert {"estimated_cost_usd", "price_snapshot"} <= cols
    assert legacy == (10, None, None)   # pre-migration rows stay, still unpriced
    assert total == 2



def test_a_labelled_reviewer_override_resolves_to_the_bare_api_id(monkeypatch):
    import fleet_lib.models as m
    monkeypatch.setenv("ADVERSARIAL_REVIEWER_MODEL", "openrouter:org/some-model")
    assert m.get_reviewer_model() == "org/some-model"
    monkeypatch.setenv("ADVERSARIAL_REVIEWER_MODEL", "qwen2.5:3b")  # a tag, not a label
    assert m.get_reviewer_model() == "qwen2.5:3b"
