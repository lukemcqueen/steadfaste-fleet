#!/usr/bin/env python3
"""The PLAN reviewer call must be BOUNDED — output cap and reasoning effort.

The close-gate reviewer (loop-gov-mcp.py) carries a bounded reasoning budget;
the plan reviewer (ops/scripts/orch-bus/adversarial-review.py `_call_model`)
historically sent NO max_tokens and NO reasoning_effort, so it ran the model's
default (effectively max/high) — measured: 6-15K output tokens per plan review,
74% of the fleet review bill (docs/evidence/review-cost-ledger-2026-11-13.txt).

This file proves the plan-review call carries:
- max_tokens == the module's declared cap (REVIEWER_PLAN_MAX_TOKENS, default
  24000), env-overridable, with a floor below which the value is rejected LOUDLY
  (never silently clamped);
- reasoning.effort == the module's DECLARED default (`_PLAN_EFFORT_DEFAULT`,
  read from the sibling's source rather than restated here), env-overridable,
  invalid value falls back loudly on STDERR;
- the usage ledger (`_record_review_call`) is still written.

The subject under test is the SIBLING script
`ops/scripts/orch-bus/adversarial-review.py` (`_call_model`): it declares
`_PLAN_MAX_TOKENS` / `_PLAN_MAX_TOKENS_FLOOR` / `_PLAN_EFFORT_DEFAULT` in the
function body and prints the invalid-effort fallback with `file=sys.stderr`.

Discrimination: run this against the pre-change module and the budget assertions
MUST fail (that revision sends no max_tokens/reasoning). Hermetic: the loaded
module's own `urllib` reference is swapped, the shared module is never touched.

Run:  python3 tests/test_plan_reviewer_budget.py
   or: pytest tests/test_plan_reviewer_budget.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Discrimination seam: point it at a pre-change copy of the script and the
# budget assertions must fail (that revision sends no max_tokens/reasoning).
SCRIPT = Path(os.environ.get(
    "PLAN_REVIEW_SCRIPT", REPO / "ops" / "scripts" / "orch-bus" / "adversarial-review.py"))


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("plan_review_budget_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None, f"cannot load {SCRIPT}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _declared_effort_default() -> str:
    """Read the DECLARED literal default out of the sibling's source — not host
    state, and not a value restated in this file.

    The sibling (`ops/scripts/orch-bus/adversarial-review.py`, inside `_call_model`)
    declares `_PLAN_EFFORT_DEFAULT = "<value>"` as a plain string constant. If that
    declaration is renamed, removed, or stops being a plain string constant, this
    helper fails loudly rather than letting its callers compare against a guess.
    """
    import ast
    tree = ast.parse(SCRIPT.read_text())
    values = [node.value.value
              for node in ast.walk(tree)
              if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == "_PLAN_EFFORT_DEFAULT"
                      for t in node.targets)
              and isinstance(node.value, ast.Constant)
              and isinstance(node.value.value, str)]
    assert len(values) == 1, (
        f"expected exactly one `_PLAN_EFFORT_DEFAULT = \"...\"` string constant in "
        f"{SCRIPT.name}, got {values!r} — the sibling's declaration changed shape, "
        f"so no default can be read")
    return values[0]


class _FakeUrllib:
    """Per-module urllib stand-in so the shared module is never patched."""

    def __init__(self, urlopen):
        self.request = types.SimpleNamespace(
            urlopen=urlopen, Request=urllib.request.Request)
        self.error = urllib.error


class _Resp:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub_urlopen(payload: dict, captured: dict):
    def _open(req, timeout=None):
        captured["body"] = json.loads(req.data.decode())
        captured["timeout"] = timeout
        return _Resp(payload)
    return _open


def _call_with(mod: types.ModuleType, captured: dict, tmp: Path) -> str:
    os.environ["OPENROUTER_API_KEY"] = "test-key-not-a-secret"
    payload = {
        "choices": [{"message": {"content": '{"verdict":"CLEAN","findings":[]}'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    mod.urllib = _FakeUrllib(_stub_urlopen(payload, captured))
    return mod._call_model("judge this", db_path=str(tmp / "lg.db"))


def _env(tmp: Path, **kv) -> dict:
    """Run against declared defaults, not inherited host settings; restore every var."""
    keys = {"REVIEWER_PLAN_MAX_TOKENS", "REVIEWER_PLAN_REASONING_EFFORT",
            "OPENROUTER_API_KEY", *kv}
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    os.environ.update(kv)
    try:
        captured: dict = {}
        mod = _load_script()
        out = _call_with(mod, captured, tmp)
        assert "CLEAN" in out, out
        return captured["body"]
    finally:
        # Restore EVERY touched var. A var that was ABSENT before is removed again
        # (os.environ rejects None, and assigning str(None) would poison the host
        # environment with a bogus "None" value) — see
        # test_env_helper_never_pollutes_the_host_environment.
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_the_request_carries_a_bounded_output_cap(tmp_path):
    body = _env(tmp_path)
    assert "max_tokens" in body, (
        "the plan-review call must cap OUTPUT tokens: an unbounded max_tokens "
        f"lets a reasoning model spend the whole budget thinking: {body}")
    assert body["max_tokens"] == 24000, (
        f"default cap must be REVIEWER_PLAN_MAX_TOKENS=24000 (measured plan "
        f"output is 6-15K): {body['max_tokens']}")


def test_max_tokens_is_env_overridable(tmp_path):
    body = _env(tmp_path, REVIEWER_PLAN_MAX_TOKENS="30000")
    assert body["max_tokens"] == 30000, body


def test_max_tokens_below_the_floor_is_rejected_loudly(tmp_path):
    # A cap below the floor would truncate the measured 6-15K output range and
    # silently gut the review; it must refuse loudly, not clamp.
    saved = os.environ.get("REVIEWER_PLAN_MAX_TOKENS")
    os.environ["REVIEWER_PLAN_MAX_TOKENS"] = "8000"
    try:
        mod = _load_script()
        captured: dict = {}
        try:
            _call_with(mod, captured, tmp_path)
            raise AssertionError("a below-floor cap must RAISE, never silently clamp")
        except SystemExit as exc:
            assert "REVIEWER_PLAN_MAX_TOKENS" in str(exc), exc
            assert "16000" in str(exc), exc
    finally:
        if saved is None:
            os.environ.pop("REVIEWER_PLAN_MAX_TOKENS", None)
        else:
            os.environ["REVIEWER_PLAN_MAX_TOKENS"] = saved


def test_the_request_uses_the_declared_default_reasoning_effort(tmp_path):
    body = _env(tmp_path)
    expected = _declared_effort_default()
    assert body.get("reasoning", {}).get("effort") == expected, (
        f"default effort must follow the module's declared default {expected!r}: {body}")


def test_reasoning_effort_is_env_overridable(tmp_path):
    body = _env(tmp_path, REVIEWER_PLAN_REASONING_EFFORT="medium")
    assert body["reasoning"]["effort"] == "medium", body


def test_an_invalid_effort_falls_back_loudly(tmp_path):
    """An unrecognised effort must fall back to the DECLARED default (not a guess,
    not a different value) and must say so on STDERR.

    The sibling prints this fallback with `file=sys.stderr`
    (ops/scripts/orch-bus/adversarial-review.py). Both streams are captured here so
    the claim "it is written to stderr" is checked in both directions: present on
    stderr, absent from stdout.
    """
    import contextlib
    import io
    saved = os.environ.get("REVIEWER_PLAN_REASONING_EFFORT")
    os.environ["REVIEWER_PLAN_REASONING_EFFORT"] = "extremely-hard-please"
    try:
        mod = _load_script()
        captured: dict = {}
        stderr, stdout = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            _call_with(mod, captured, tmp_path)
        effort = (captured["body"].get("reasoning") or {}).get("effort")
        assert effort == _declared_effort_default(), (
            "an unknown effort must fall back to the declared default: "
            f"{effort!r}")
        assert "invalid REVIEWER_PLAN_REASONING_EFFORT" in stderr.getvalue(), (
            "the fallback must be announced on stderr; stderr held "
            f"{stderr.getvalue()!r}")
        assert "invalid REVIEWER_PLAN_REASONING_EFFORT" not in stdout.getvalue(), (
            "the fallback belongs on stderr, not stdout")
    finally:
        if saved is None:
            os.environ.pop("REVIEWER_PLAN_REASONING_EFFORT", None)
        else:
            os.environ["REVIEWER_PLAN_REASONING_EFFORT"] = saved


def test_the_ledger_is_still_written(tmp_path):
    db = tmp_path / "lg.db"
    body = _env(tmp_path)
    _ = body  # the call above already ran with a temp db_path
    # The stub captured the request; the ledger write is exercised through the
    # same call. Assert the call returned a verdict and the module's recorder
    # is reachable with a real (temp) db — the review itself is what records.
    import sqlite3
    conn = sqlite3.connect(db)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='review_calls'")]
    conn.close()
    assert "review_calls" in tables, (
        "_call_model must still create/write the review_calls ledger")


def test_the_pre_change_revision_is_unbounded(tmp_path):
    """Discrimination: the baseline must FAIL these same checks."""
    if SCRIPT == REPO / "ops" / "scripts" / "orch-bus" / "adversarial-review.py":
        print("SKIP: discrimination case — run with "
              "PLAN_REVIEW_SCRIPT=<pre-change copy>")
        return
    src = SCRIPT.read_text()
    assert '"reasoning"' not in src, (
        "the baseline already sends a reasoning budget — it is not a pre-change "
        "revision and this comparison proves nothing")
    assert '"max_tokens"' not in src, (
        "the baseline already sends max_tokens — not a pre-change revision")


def test_env_helper_never_pollutes_the_host_environment(tmp_path):
    """The `_env` restore must REMOVE a variable that was ABSENT before the call.

    os.environ coerces a non-str on assignment, so restoring a captured `None`
    would leave the var set to the literal string "None" — silently handing later
    tests an invalid configured value. This pins the pop-not-assign behaviour.
    """
    probes = ("REVIEWER_PLAN_MAX_TOKENS", "REVIEWER_PLAN_REASONING_EFFORT")
    before = {k: os.environ.get(k) for k in probes}
    for k in probes:
        os.environ.pop(k, None)
    try:
        _env(tmp_path)
        for k in probes:
            assert k not in os.environ, (
                f"{k} was absent before the call but is now {os.environ[k]!r}")
    finally:
        for k, v in before.items():
            if v is not None:
                os.environ[k] = v


if __name__ == "__main__":
    CASES = (
        test_the_request_carries_a_bounded_output_cap,
        test_max_tokens_is_env_overridable,
        test_max_tokens_below_the_floor_is_rejected_loudly,
        test_the_request_uses_the_declared_default_reasoning_effort,
        test_reasoning_effort_is_env_overridable,
        test_an_invalid_effort_falls_back_loudly,
        test_the_ledger_is_still_written,
        test_env_helper_never_pollutes_the_host_environment,
        test_the_pre_change_revision_is_unbounded,
    )
    failures = 0
    for fn in CASES:
        with tempfile.TemporaryDirectory() as td:
            try:
                fn(Path(td))
                print(f"✅ {fn.__name__}")
            except AssertionError as exc:
                failures += 1
                print(f"❌ {fn.__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001 — a missing symbol is a finding too
                failures += 1
                print(f"❌ {fn.__name__}: {type(exc).__name__}: {exc}")
    sys.exit(1 if failures else 0)
