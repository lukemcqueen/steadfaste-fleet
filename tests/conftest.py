"""Shared pytest fixtures for the steadfaste-fleet test suite.

Hermeticity contract (slice 74f2ac46 — precommit test-DB isolation):
the global git `core.hookspath` (~/.steadfaste-fleet/hooks) fires the
pre-commit-score hook on EVERY `git commit` — including commits made inside
pytest temp repos (test_bus_task_context.py, test_executor_context_builder.py,
...). Without isolation those commits wrote `precommit-<testrepo>-HEAD/*`
rows into the PROD loop-governance DB, polluting the review queue (5,628
fixture rows cleared by the orchestrator batch on 2026-08-26).

This autouse session fixture points the scorer at a SCRATCH sqlite DB so test
commits stay hermetic — same pattern as task-db/review-sweep hermetic tests.
"""

import importlib.util
import os
import pathlib
import sys
import tempfile

import pytest

# A git hook exports its repository-location variables, and they override
# `git -C <tmpdir>`: a fixture running under a hook would then init/config/commit in
# the REAL repository (ADV-12478-1).
for _key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
    os.environ.pop(_key, None)

# An exported author or committer identity overrides the one a test gives its own
# throwaway repo (`git -c user.name=…`, a repo-local config), so every test that tells
# two authors apart sees one: 11 failures on the CI box, 2026-12-23. Tests that commit
# get an identity from _no_host_wide_hooks below.
for _key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
    os.environ.pop(_key, None)

# ── Missing `mcp` must not abort the whole run (2026-12-03 friction review) ──
# Many tests load mcp-servers/*.py, which `sys.exit(1)` at import when the `mcp`
# package is absent. During collection that SystemExit is an INTERNALERROR that
# aborts the ENTIRE session — so `python3 -m pytest tests/` on a bare python ran
# nothing (CI red on every run; agents fell back to single files). Without `mcp`
# those modules are skipped and NAMED in the report header; with the fleet venv
# (`~/.steadfaste-fleet/venv/bin/python -m pytest tests/`) or CI
# (`pip install -r requirements-dev.txt`) nothing is skipped.
_HERE = pathlib.Path(__file__).parent
collect_ignore = []
if importlib.util.find_spec("mcp") is None:
    collect_ignore = sorted(
        str(p.relative_to(_HERE)) for p in _HERE.rglob("test_*.py")
        if "mcp-servers" in p.read_text(errors="ignore")
    )


def pytest_configure(config):
    """No test reaches this host's live governance store, state or logs (tests/plugins/stand_in_home.py)."""
    from stand_in_home import isolate
    isolate(config)


def pytest_report_header(config):
    if collect_ignore:
        return [f"WARNING: `mcp` not installed — {len(collect_ignore)} MCP-server test "
                "module(s) NOT collected. Run with ~/.steadfaste-fleet/venv/bin/python "
                "or `pip install -r requirements-dev.txt` for the full suite."]
    return []


@pytest.fixture(scope="session", autouse=True)
def _hermetic_precommit_db(tmp_path_factory):
    """Point pre-commit-score at a scratch DB for every test in the suite.

    pre-commit-score reads PRE_COMMIT_SCORE_DB (default: the PROD
    ~/.steadfaste-fleet/data/loop-governance.db). Subprocesses spawned by tests
    (git commit) inherit os.environ, so the hook writes to the scratch DB and
    the prod review queue never sees test-fixture cycles.
    """
    scratch = tmp_path_factory.mktemp("precommit-scratch")
    os.environ["PRE_COMMIT_SCORE_DB"] = str(scratch / "loop-governance.db")
    yield


@pytest.fixture(scope="session", autouse=True)
def _no_real_notifications(tmp_path_factory):
    """A test run must NEVER be able to message the human.

    `lib/telegram_notify` resolves its token from TELEGRAM_NOTIFY_ENV_FILE and
    sends to TELEGRAM_HOME_CHANNEL, and nothing in the suite pointed either away
    from production — so any test driving a notify path sent a REAL message.
    Observed (Luke, 2026-10-02): tests/test_task_db_unit.py's
    `test_shell_payload_stored_as_literal` calls cmd_add("learn $(whoami) —
    literal", …), which post-commits a task-event, so a full-suite run delivered
    "[esther] task-event / learn $(whoami) — literal: ⏳ pending (<uuid>)" to
    Telegram ~every time. The case only intends to prove the string is stored as
    a LITERAL, never that it notifies.

    Fail-safe: point the env file at a path that does not exist (no token →
    notify() logs a skip and returns False) and clear the home channel. A test
    that genuinely exercises the send path sets its own TELEGRAM_NOTIFY_ENV_FILE
    via monkeypatch — test_telegram_notify_unit.py already does.
    """
    scratch = tmp_path_factory.mktemp("notify-off")
    os.environ["TELEGRAM_NOTIFY_ENV_FILE"] = str(scratch / "absent.env")
    os.environ["TELEGRAM_NOTIFY_STATE_DIR"] = str(scratch / "state")
    os.environ.pop("TELEGRAM_HOME_CHANNEL", None)
    yield


@pytest.fixture(scope="session", autouse=True)
def _no_host_wide_hooks(tmp_path_factory):
    """Point GIT_CONFIG_GLOBAL at a minimal config so throwaway test repos
    never inherit the host's global core.hooksPath.

    This host sets core.hooksPath globally to the fleet hooks, and the
    pre-commit hook REFUSES bare commits and AGENTS.md-less commits — so any
    test that creates a temp repo and runs `git commit` dies in setup (the
    same fragility test_session_scoped_review's _sandbox_hooks documents).
    The suite's temp repos are deliberately governance-free: point every
    subprocess git at a minimal global config (identity only, no hooksPath).

    The fleet repo itself is unaffected: its own core.hooksPath is set
    repo-locally and still fires the hooks. A hook-behaviour test that
    genuinely needs the fleet hooks in a temp repo opts back in per repo
    (core.hooksPath = ~/.steadfaste-fleet/hooks), never via the global.
    """
    import subprocess as _sp

    cfg = tmp_path_factory.mktemp("gitconfig") / "global"
    name = _sp.run(["git", "config", "--global", "user.name"],
                   capture_output=True, text=True).stdout.strip() or "test"
    email = _sp.run(["git", "config", "--global", "user.email"],
                    capture_output=True, text=True).stdout.strip() or "test@localhost"
    cfg.write_text(f"[user]\n\tname = {name}\n\temail = {email}\n")
    os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
    yield


# ── Harness-neutral environment for every test (2026-12-03) ──────────────────
# A suite launched from inside an agent session inherits that session's identity
# and model routing: CLAUDE_CODE_SESSION_ID made the per-repo-fallback tests
# resolve "env:CLAUDE_CODE_SESSION_ID", and ANTHROPIC_MODEL / *_DEFAULT_*_MODEL
# leaked a host model into reviewer-model resolution. Tests that need one of
# these set it themselves with monkeypatch, which still works on top of this.
_HARNESS_ENV = (
    "FLEET_SESSION_KEY", "PI_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID",
    "ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
)


@pytest.fixture(autouse=True)
def _harness_neutral_env(monkeypatch):
    for name in _HARNESS_ENV:
        monkeypatch.delenv(name, raising=False)


# ── No test ever runs a REAL reviewer (2026-12-09) ───────────────────────────
# The reviewer backend is resolved process env first, then the host's fleet
# .env files (fleet_lib.envfile). A host whose ~/.steadfaste-fleet/.env says
# ADVERSARIAL_REVIEW_BACKEND=claude made tests that stub only the HTTP path
# (test_plan_reviewer_budget, test_adversarial_review_retry, ...) launch a real,
# paid `claude` Opus review with a 900 s timeout: runs stalled for 20+ minutes.
# Pinning the code default in the process env outranks every file, so each test
# sees the same backend on every host. A test of the claude backend sets it
# itself with monkeypatch.setenv (or passes env=), which still wins.
@pytest.fixture(autouse=True)
def _no_real_reviewer(monkeypatch):
    monkeypatch.setenv("ADVERSARIAL_REVIEW_BACKEND", "llm")


# ── No test runs the REAL janitors (2026-12-17) ──────────────────────────────
# begin_change/end_change now sweep worktrees and temp trees (loop-gov-mcp
# _run_cleanup). A test that drives them must not touch the host; the cleanup
# tests unset this themselves.
@pytest.fixture(autouse=True)
def _no_harness_cleanup(monkeypatch):
    monkeypatch.setenv("FLEET_NO_HARNESS_CLEANUP", "1")


@pytest.fixture
def script_sandbox(tmp_path, monkeypatch):
    """For a test that runs a script's own main(): HOME, temp files, os.environ and sys.path are its own.

    Scripts set environment variables, extend sys.path and leave temp dirs behind. Under a shared pytest
    process that reaches the next test, and a real HOME reaches this host's live state.
    """
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()
    env, path = dict(os.environ), list(sys.path)
    os.environ.update(HOME=str(home), TMPDIR=str(tmp))
    os.environ.pop("FLEET_DEPLOY_HOME", None)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    yield tmp_path
    sys.path[:] = path
    os.environ.clear()
    os.environ.update(env)
