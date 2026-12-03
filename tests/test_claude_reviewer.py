#!/usr/bin/env python3
"""Adversarial reviewers run on Claude Opus via the claude CLI's SUBSCRIPTION login,
never OpenRouter and never a billed API key (operator directive 2026-12-03).

Contract under test (ops/scripts/fleet_lib/claude_reviewer.py + its two callers):
  * ADVERSARIAL_REVIEW_BACKEND=claude routes EVERY reviewer surface there: the close
    gate's heavy AND light tiers (loop-gov _call_reviewer) and the plan review
    (adversarial-review.py _call_model). None of them calls OpenRouter on that setting.
  * The child is isolated: every ANTHROPIC_* variable stripped (so it cannot reach an
    API key, a proxy base URL or an inherited model name), and every switch/credential
    for another billed provider (CLAUDE_CODE_USE_*, AWS_*, GOOGLE_*, CLOUD_ML_*,
    VERTEX_*); no user settings/hooks, no MCP servers, no plan mode, and no tools by
    default (opt-in: a subset of Read/Grep/Glob only).
  * Fail CLOSED on billing: the CLI's own init event must report apiKeySource 'none'
    (the subscription login). Anything else is refused BEFORE its answer is used.
  * Fail CLOSED on failure: no init, an error result, empty text, a non-zero exit or a
    missing CLI all raise — and the callers do NOT fall back to OpenRouter.

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_claude_reviewer.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
MODULE = SCRIPTS / "fleet_lib" / "claude_reviewer.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
_ABSENT = (Path("/nonexistent/claude-reviewer-test/managed-settings.json"),)


def _cr():
    spec = importlib.util.spec_from_file_location("claude_reviewer_t", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.MANAGED_SETTINGS_PATHS = _ABSENT   # never the host's real files (ADV-11181-5, r4)
    return mod


@pytest.fixture(autouse=True)
def _no_host_managed_settings(monkeypatch, tmp_path):
    """ADV-11181-5 (r4): never read this host's real managed-settings files."""
    import fleet_lib.claude_reviewer as live  # the module loop-gov / adversarial-review import
    monkeypatch.setattr(live, "MANAGED_SETTINGS_PATHS", _ABSENT, raising=False)
    # ADV-11181-4 (r5): the module resolves settings via fleet_lib.envfile, which also reads
    # the host's fleet .env files; pin every knob in the process env so results never depend
    # on the host. Tests that need a value set it explicitly (monkeypatch.setenv overrides).
    for name, value in (("CLAUDE_REVIEWER_MODEL", "opus"), ("CLAUDE_REVIEWER_TOOLS", ""),
                        ("CLAUDE_REVIEWER_CLI", "claude"), ("ADVERSARIAL_REVIEW_BACKEND", "llm")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FLEET_ENV_FILE", str(tmp_path / "no-fleet.env"))
    yield


def _stream(api_key_source="none", result="REVIEW-TEXT", is_error=False, init=True,
            tools=None):
    lines = []
    if init:
        lines.append({"type": "system", "subtype": "init", "apiKeySource": api_key_source,
                      "model": "claude-opus-5-5", "tools": [] if tools is None else tools})
    lines.append({"type": "result", "subtype": "success", "is_error": is_error,
                  "result": result, "usage": {"input_tokens": 10,
                                              "cache_read_input_tokens": 5,
                                              "cache_creation_input_tokens": 1,
                                              "output_tokens": 7}})
    return "\n".join(json.dumps(x) for x in lines) + "\n"


# ── command + environment ──────────────────────────────────────────────────

def test_command_is_isolated_opus_with_no_file_access_by_default():
    """ADV-11181-1/2: no plan mode (its injected instructions conflict with the
    JSON-only template), and NO tools by default — the review template's premise is
    that the reviewer has no file access and judges only the material."""
    cr = _cr()
    cmd = cr.build_command({})
    assert cmd[0] == "claude" and "-p" in cmd
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in cmd
    assert "--permission-mode" not in cmd and "plan" not in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"


def test_tools_opt_in_is_read_only_only():
    cr = _cr()
    cmd = cr.build_command({"CLAUDE_REVIEWER_TOOLS": "Read,Grep,Glob"})
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
    for bad in ("Read,Write", "Bash", "Edit", "Read,Grep,Glob,NotebookEdit", "WebFetch"):
        with pytest.raises(cr.ReviewerError):
            cr.build_command({"CLAUDE_REVIEWER_TOOLS": bad})


def test_timeout_message_names_the_effective_timeout(tmp_path, monkeypatch):
    """ADV-11181-3: no 'exceeded Nones'."""
    cr = _cr()
    import subprocess as sp

    def slow(*a, **k):
        raise sp.TimeoutExpired(cmd="claude", timeout=k.get("timeout"))

    monkeypatch.setattr(cr.subprocess, "run", slow)
    with pytest.raises(cr.ReviewerError) as exc:
        cr.call_claude_reviewer("p")
    assert "exceeded 900s" in str(exc.value)


def test_model_and_cli_are_configurable():
    cr = _cr()
    cmd = cr.build_command({"CLAUDE_REVIEWER_MODEL": "claude-opus-5-5",
                            "CLAUDE_REVIEWER_CLI": "/opt/x/claude"})
    assert cmd[0] == "/opt/x/claude"
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"


def test_child_env_strips_every_anthropic_variable():
    cr = _cr()
    env = cr.child_env({"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "k",
                        "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "u",
                        "ANTHROPIC_MODEL": "deepseek/x", "ANTHROPIC_FUTURE_THING": "y",
                        "CLAUDE_CODE_SESSION_ID": "s", "CLAUDECODE": "1",
                        "OPENROUTER_API_KEY": "o",
                        # other billed providers the CLI can be switched to (ADV-11181-1, r2)
                        "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1",
                        "CLAUDE_CODE_USE_FOUNDRY": "1", "AWS_ACCESS_KEY_ID": "a",
                        "AWS_PROFILE": "p", "GOOGLE_APPLICATION_CREDENTIALS": "g",
                        "CLOUD_ML_REGION": "r", "VERTEX_REGION_CLAUDE_X": "v",
                        # the subscription's own headless token is KEPT
                        "CLAUDE_CODE_OAUTH_TOKEN": "sub"})
    assert not [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_",
                                                "GOOGLE_", "CLOUD_ML_", "VERTEX_"))]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sub"
    assert "CLAUDE_CODE_SESSION_ID" not in env and "CLAUDECODE" not in env
    assert "OPENROUTER_API_KEY" not in env
    assert env["PATH"] == "/bin" and env["HOME"] == "/h"


# ── stream parsing: the billing gate ──────────────────────────────────────

def test_subscription_answer_is_returned_with_usage():
    cr = _cr()
    text, usage = cr.parse_stream(_stream())
    assert text == "REVIEW-TEXT"
    assert usage == {"prompt_tokens": 16, "completion_tokens": 7}


@pytest.mark.parametrize("source", ["ANTHROPIC_API_KEY", "apiKeyHelper", "user", ""])
def test_any_non_subscription_credential_is_refused(source):
    cr = _cr()
    with pytest.raises(cr.ReviewerBillingRefused) as exc:
        cr.parse_stream(_stream(api_key_source=source))
    assert "apiKeySource" in str(exc.value)


@pytest.mark.parametrize("stream", [
    _stream(init=False),                      # no init event: cannot prove the credential
    _stream(is_error=True),                   # CLI reported an error result
    _stream(result="   "),                    # empty answer is not a verdict
    "",                                       # no output at all
    "not json\n",
    '"x"\n', "3\n", "[1, 2]\n",                # valid JSON, not an event object
])
def test_unprovable_or_failed_runs_are_refused(stream):
    cr = _cr()
    with pytest.raises(cr.ReviewerError):
        cr.parse_stream(stream)


def test_init_reporting_unrequested_tools_is_refused():
    """ADV-11181-1 (r4): 'no tools' is enforced from the CLI's own init event, the
    same way the credential is — not only from the argv we passed."""
    cr = _cr()
    with pytest.raises(cr.ReviewerError) as exc:
        cr.parse_stream(_stream(tools=["Bash", "Read"]))
    assert "tools" in str(exc.value)
    # an opted-in read-only subset is accepted when it was requested
    text, _ = cr.parse_stream(_stream(tools=["Read", "Grep"]),
                              allowed_tools=frozenset({"Read", "Grep", "Glob"}))
    assert text == "REVIEW-TEXT"
    with pytest.raises(cr.ReviewerError):
        cr.parse_stream(_stream(tools=["Read", "Write"]),
                        allowed_tools=frozenset({"Read", "Grep", "Glob"}))


def test_any_billed_init_among_several_is_refused():
    """ADV-11181-4 (r2): a billed init followed by a 'none' init must not pass."""
    cr = _cr()
    billed = json.dumps({"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"})
    with pytest.raises(cr.ReviewerBillingRefused):
        cr.parse_stream(billed + "\n" + _stream())


def test_init_without_the_field_is_refused_with_an_accurate_message():
    cr = _cr()
    no_field = json.dumps({"type": "system", "subtype": "init"}) + "\n"
    tail = _stream(init=False)
    with pytest.raises(cr.ReviewerBillingRefused) as exc:
        cr.parse_stream(no_field + tail)
    assert "no init event" not in str(exc.value) and "apiKeySource" in str(exc.value)


def test_managed_settings_that_switch_provider_are_refused(tmp_path):
    """ADV-11181-2 (r3): managed/enterprise settings load regardless of
    --setting-sources, so an `env` block there could switch the CLI to a billed
    provider behind the process-env scrub. Refuse before running."""
    cr = _cr()
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}))
    with pytest.raises(cr.ReviewerBillingRefused) as exc:
        cr.check_managed_settings([managed])
    assert "CLAUDE_CODE_USE_BEDROCK" in str(exc.value)
    managed.write_text(json.dumps({"apiKeyHelper": "/bin/echo k"}))
    with pytest.raises(cr.ReviewerBillingRefused):
        cr.check_managed_settings([managed])
    # positive controls: absent file, unrelated managed settings, unreadable JSON is refused
    cr.check_managed_settings([tmp_path / "absent.json"])
    managed.write_text(json.dumps({"permissions": {"deny": ["Bash"]}, "env": {"FOO": "1"}}))
    cr.check_managed_settings([managed])
    managed.write_text("{not json")
    with pytest.raises(cr.ReviewerError):
        cr.check_managed_settings([managed])
    managed.write_text("[1, 2]")   # parses, but not a settings object: cannot be judged
    with pytest.raises(cr.ReviewerError):
        cr.check_managed_settings([managed])
    managed.write_text(json.dumps({"env": ["CLAUDE_CODE_USE_BEDROCK=1"]}))  # env not an object
    with pytest.raises(cr.ReviewerError):
        cr.check_managed_settings([managed])


def test_managed_settings_check_runs_before_the_cli(tmp_path, monkeypatch):
    cr = _cr()
    managed = tmp_path / "m.json"
    managed.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "x"}}))
    monkeypatch.setattr(cr, "MANAGED_SETTINGS_PATHS", (managed,))
    monkeypatch.setattr(cr.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("CLI ran")))
    with pytest.raises(cr.ReviewerBillingRefused):
        cr.call_claude_reviewer("p", timeout=5)


def test_billing_refusal_is_a_reviewer_error():
    cr = _cr()
    assert issubclass(cr.ReviewerBillingRefused, cr.ReviewerError)


# ── end to end against a fake claude binary ───────────────────────────────

def _fake_cli(tmp_path: Path, api_key_source="none", rc=0) -> Path:
    """A stand-in `claude` that records its argv/env/stdin and prints a stream."""
    rec = tmp_path / "rec.json"
    script = tmp_path / "claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"open({str(rec)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], "
        "'env': dict(os.environ), 'stdin': sys.stdin.read(), 'cwd': os.getcwd(), "
        "'cwd_listing': os.listdir(os.getcwd())}))\n"
        f"sys.stdout.write({_stream(api_key_source=api_key_source)!r})\n"
        f"sys.exit({rc})\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_call_runs_the_cli_with_prompt_on_stdin_and_scrubbed_env(tmp_path, monkeypatch):
    cr = _cr()
    cli = _fake_cli(tmp_path)
    monkeypatch.setenv("CLAUDE_REVIEWER_CLI", str(cli))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    monkeypatch.setenv("ANTHROPIC_MODEL", "deepseek/deepseek-v4-flash-0731")
    text, usage = cr.call_claude_reviewer("THE PROMPT", timeout=30, cwd=str(tmp_path))
    rec = json.loads((tmp_path / "rec.json").read_text())
    assert text == "REVIEW-TEXT" and usage["completion_tokens"] == 7
    assert rec["stdin"] == "THE PROMPT"
    assert not [k for k in rec["env"] if k.startswith("ANTHROPIC_")]
    assert Path(rec["cwd"]).resolve() == tmp_path.resolve()


def test_default_cwd_is_a_neutral_empty_dir_not_the_working_tree(tmp_path, monkeypatch):
    """ADV-11181-2: the working tree may differ from the reviewed range, so the
    reviewer does not start inside it unless a caller asks."""
    cr = _cr()
    monkeypatch.setenv("CLAUDE_REVIEWER_CLI", str(_fake_cli(tmp_path)))
    monkeypatch.chdir(REPO)
    cr.call_claude_reviewer("p", timeout=30)
    rec = json.loads((tmp_path / "rec.json").read_text())
    assert Path(rec["cwd"]).resolve() != REPO.resolve()
    assert rec["cwd_listing"] == []   # empty AT RUN TIME (the dir is removed afterwards)


def test_call_refuses_a_billed_credential_end_to_end(tmp_path, monkeypatch):
    cr = _cr()
    monkeypatch.setenv("CLAUDE_REVIEWER_CLI", str(_fake_cli(tmp_path, "ANTHROPIC_API_KEY")))
    with pytest.raises(cr.ReviewerBillingRefused):
        cr.call_claude_reviewer("p", timeout=30)


def test_call_refuses_nonzero_exit_and_missing_cli(tmp_path, monkeypatch):
    cr = _cr()
    monkeypatch.setenv("CLAUDE_REVIEWER_CLI", str(_fake_cli(tmp_path, rc=2)))
    with pytest.raises(cr.ReviewerError):
        cr.call_claude_reviewer("p", timeout=30)
    monkeypatch.setenv("CLAUDE_REVIEWER_CLI", str(tmp_path / "does-not-exist"))
    with pytest.raises(cr.ReviewerError):
        cr.call_claude_reviewer("p", timeout=30)


def test_backend_switch_reads_the_fleet_setting(monkeypatch):
    cr = _cr()
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    assert cr.is_claude_backend()
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "llm")
    assert not cr.is_claude_backend()


# ── loop-gov: every tier goes to claude, never OpenRouter ─────────────────

@pytest.fixture()
def gov(monkeypatch):
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location(
        "loop_gov_claude_t", REPO / "mcp-servers" / "loop-gov-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = {"llm": 0, "claude": 0}

    def no_llm(*a, **k):
        calls["llm"] += 1
        raise AssertionError("OpenRouter reviewer called on the claude backend")

    def fake_claude(prompt, timeout=None, cwd=None):
        calls["claude"] += 1
        return '{"verdict": "CLEAN", "findings": []}', {"prompt_tokens": 1,
                                                        "completion_tokens": 1}

    monkeypatch.setattr(mod, "_call_reviewer_llm", no_llm)
    monkeypatch.setattr(mod, "_reviewer_timeout", lambda cx, backend: 30)
    monkeypatch.setattr(mod, "call_claude_reviewer", fake_claude)
    monkeypatch.setattr(mod, "_record_review_call", lambda *a, **k: None)
    return mod, calls


@pytest.mark.parametrize("tier", ["light", "heavy"])
def test_close_gate_routes_every_tier_to_claude(gov, monkeypatch, tier):
    mod, calls = gov
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    monkeypatch.setattr(mod, "_tier", lambda cx: tier)
    out = mod._call_reviewer("prompt", author="someone", cx={"x": 1})
    assert "CLEAN" in out and calls == {"llm": 0, "claude": 1}


def test_close_gate_positive_control_llm_backend_still_uses_llm(gov, monkeypatch):
    """Anti-vacuity: the no_llm spy is live — on the llm backend it IS called."""
    mod, calls = gov
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "llm")
    with pytest.raises(AssertionError):
        mod._call_reviewer("prompt", author="someone", cx=None)
    assert calls["llm"] == 1 and calls["claude"] == 0


def test_close_gate_claude_failure_is_not_retried_on_openrouter(gov, monkeypatch):
    mod, calls = gov
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")

    def broken(prompt, timeout=None, cwd=None):
        raise mod.ReviewerError("not logged in")

    monkeypatch.setattr(mod, "call_claude_reviewer", broken)
    with pytest.raises(Exception) as exc:
        mod._call_reviewer("prompt", author="someone", cx=None)
    assert "not logged in" in str(exc.value) and calls["llm"] == 0


@pytest.mark.parametrize("tier", ["light", "heavy", None])
def test_close_gate_claude_every_tier_stays_under_the_client_ceiling(monkeypatch, tier):
    """ADV-11181-2 (r2): the claude light tier uses the agent budget, which must be
    clamped below the MCP client's 300s window (a hang would hold the lock unseen)."""
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location(
        "loop_gov_claude_ceiling_t", REPO / "mcp-servers" / "loop-gov-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = {}
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    monkeypatch.delenv(mod.CLIENT_MARKER_ENV, raising=False)
    if tier is not None:
        monkeypatch.setattr(mod, "_tier", lambda cx: tier)
    monkeypatch.setattr(mod, "_record_review_call", lambda *a, **k: None)

    def fake(prompt, timeout=None, cwd=None):
        seen["timeout"] = timeout
        return "{}", {}

    monkeypatch.setattr(mod, "call_claude_reviewer", fake)
    cx = None if tier is None else {"added": 5000, "removed": 5000, "files": 50}
    mod._call_reviewer("p", author="a", cx=cx)
    assert 0 < seen["timeout"] <= mod._reviewer_timeout_ceiling() < 300


def test_close_gate_writes_a_real_unpriced_claude_usage_row(monkeypatch, tmp_path):
    """ADV-11181-1 (r5): drive the REAL _record_review_call (not a stub) through
    _call_reviewer_claude into a throwaway DB and read the row back."""
    pytest.importorskip("mcp")
    import sqlite3
    spec = importlib.util.spec_from_file_location(
        "loop_gov_claude_row_t", REPO / "mcp-servers" / "loop-gov-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LOOP_DB = tmp_path / "loop-governance.db"
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    monkeypatch.setattr(mod, "call_claude_reviewer",
                        lambda prompt, timeout=None, cwd=None:
                        ('{"verdict": "CLEAN"}', {"prompt_tokens": 120, "completion_tokens": 30}))
    assert mod._call_reviewer_claude("p", timeout=10) == '{"verdict": "CLEAN"}'
    conn = sqlite3.connect(str(mod.LOOP_DB))
    rows = conn.execute("SELECT source, reviewer_model, prompt_tokens, completion_tokens, "
                        "estimated_cost_usd FROM review_calls").fetchall()
    conn.close()
    assert rows == [("close", "claude:opus", 120, 30, None)], rows


def test_close_gate_records_claude_as_the_reviewer(gov, monkeypatch):
    mod, _ = gov
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    monkeypatch.setenv("CLAUDE_REVIEWER_MODEL", "opus")
    monkeypatch.setattr(mod, "_tier", lambda cx: "light")
    assert mod._reviewer_label({"x": 1}) == "claude:opus"
    assert mod._reviewer_label(None) == "claude:opus"


# ── plan review (adversarial-review.py) ───────────────────────────────────

def test_plan_review_uses_claude_and_needs_no_openrouter_key(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "adv_review_claude_t", SCRIPTS / "orch-bus" / "adversarial-review.py")
    adv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adv)
    seen = {}

    def fake_claude(prompt, timeout=None, cwd=None):
        seen["prompt"] = prompt
        return "PLAN-VERDICT", {"prompt_tokens": 3, "completion_tokens": 4}

    def no_http(*a, **k):
        raise AssertionError("plan review reached OpenRouter on the claude backend")

    recorded = []
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "claude")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # no .env with a key there
    monkeypatch.setattr(adv, "call_claude_reviewer", fake_claude)
    monkeypatch.setattr(adv.urllib.request, "urlopen", no_http)
    monkeypatch.setattr(adv, "_record_review_call",
                        lambda db, source, model, usage=None: recorded.append((source, model, usage)))
    assert adv._call_model("PLAN") == "PLAN-VERDICT"
    assert seen["prompt"] == "PLAN"
    assert recorded and recorded[0][0] == "plan" and recorded[0][1].startswith("claude:")
    # the VERDICT row's reviewer must name the judge that ran, not the OpenRouter model
    assert adv._reviewer_name().startswith("claude:")
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "llm")
    assert not adv._reviewer_name().startswith("claude:")
