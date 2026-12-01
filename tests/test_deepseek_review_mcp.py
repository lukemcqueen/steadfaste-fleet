"""Hermetic tests for the fleet-owned DeepSeek review MCP server.

The module filename uses hyphens (fleet convention, matching the other
mcp-servers/*.py), so it cannot be imported by name — load it via
importlib.util.spec_from_file_location. OPENROUTER_API_KEY is set in the
environment BEFORE loading so the module's startup key check does not
sys.exit(1); the tests use a throwaway key and never make a real network call
(the error path is driven with a monkeypatched transport).
"""

import asyncio
import importlib.util
import os
from pathlib import Path

import pytest

_SERVER = Path(__file__).parent.parent / "mcp-servers" / "deepseek-review-mcp.py"
assert _SERVER.is_file(), f"server not found: {_SERVER}"


@pytest.fixture(scope="module")
def server():
    """Load the hyphen-named server module with a throwaway key in env."""
    saved = os.environ.get("OPENROUTER_API_KEY")
    os.environ["OPENROUTER_API_KEY"] = "sk-test-key-1234567890"
    try:
        spec = importlib.util.spec_from_file_location("_dsrm_under_test", str(_SERVER))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        yield mod
    finally:
        if saved is None:
            os.environ.pop("OPENROUTER_API_KEY", None)
        else:
            os.environ["OPENROUTER_API_KEY"] = saved


def _tool_names(mod):
    return [t.name for t in asyncio.run(mod.list_tools(None)).tools]


def _tool(mod, name):
    return next(t for t in asyncio.run(mod.list_tools(None)).tools if t.name == name)


class _Params:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


def test_default_model_is_the_resolved_canonical_reviewer(server):
    """The server must use the fleet's canonical resolver, including valid overrides.

    Preconditions (documented, not hidden): the module resolves DEFAULT_MODEL at
    import through fleet_lib.models.get_reviewer_model(); that resolver caches its
    routed pick for the close window and a routing failure fails closed to the same
    constant, so a second call returns the same id on this host. The id assertions
    reject the empty and the whitespace-only case unambiguously.
    """
    assert server.DEFAULT_MODEL == server.get_reviewer_model()
    assert server.DEFAULT_MODEL, "resolved reviewer model must be non-empty"
    assert server.DEFAULT_MODEL.strip() == server.DEFAULT_MODEL, \
        "resolved reviewer model must carry no surrounding whitespace"


def test_default_model_follows_the_pinned_resolver_seam():
    """HERMETIC: with fleet_lib.models pinned to a sentinel resolver, the server's
    DEFAULT_MODEL must be exactly that sentinel — proving the id comes from the
    single-source resolver and not from a literal in this file, with no dependence
    on the host's router/jev state."""
    import sys
    import types

    sentinel = "fleet/pinned-reviewer-sentinel"
    fake_pkg = types.ModuleType("fleet_lib")
    fake_mod = types.ModuleType("fleet_lib.models")
    fake_mod.get_reviewer_model = lambda: sentinel  # type: ignore[attr-defined]
    saved = {k: sys.modules.get(k) for k in ("fleet_lib", "fleet_lib.models")}
    sys.modules["fleet_lib"] = fake_pkg
    sys.modules["fleet_lib.models"] = fake_mod
    os.environ.setdefault("OPENROUTER_API_KEY", "sk-tes...7890")
    try:
        spec = importlib.util.spec_from_file_location("_dsrm_seam_under_test", str(_SERVER))
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.DEFAULT_MODEL == sentinel
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_exposes_exactly_the_three_tools(server):
    assert _tool_names(server) == ["review", "ask_deepseek", "list_available_models"]


def test_review_defaults_to_the_pinned_model(server):
    rev = _tool(server, "review")
    assert rev.input_schema["properties"]["model"]["default"] == server.DEFAULT_MODEL


@pytest.mark.parametrize("content,expected", [
    ("OPENROUTER_API_KEY=abc123\n", "abc123"),
    ("  OPENROUTER_API_KEY=abc123\n", "abc123"),          # leading whitespace
    ("export OPENROUTER_API_KEY=abc123\n", "abc123"),     # export prefix
    ('OPENROUTER_API_KEY="abc123"\n', "abc123"),          # double quotes
    ("OPENROUTER_API_KEY='abc123'\n", "abc123"),          # single quotes
    ("OPENROUTER_API_KEY=abc123\r\n", "abc123"),          # CRLF line ending
    ("OTHER=x\n", ""),                                    # absent -> ""
])
def test_read_key_from_tolerates_real_env_syntax(server, tmp_path, content, expected):
    p = tmp_path / ".env"
    p.write_text(content)
    assert server._read_key_from(str(p)) == expected


def test_read_key_from_unreadable_file_returns_empty(server, tmp_path):
    assert server._read_key_from(str(tmp_path / "does-not-exist")) == ""


def test_call_deepseek_error_is_scrubbed_and_never_a_clean_review(server, monkeypatch):
    """A 401 must raise (never return a fake review) and must scrub the key."""
    class _Fake401:
        status_code = 401
        text = '{"error":{"message":"Bad key sk-real-secret-abcdefghijkl"}}'

    monkeypatch.setattr(server.requests, "post", lambda *a, **k: _Fake401())
    with pytest.raises(RuntimeError) as exc:
        server._call_deepseek("sys", "user")
    assert "sk-" not in str(exc.value)
    assert "REDACTED" in str(exc.value)


def test_review_tool_errors_on_empty_plan(server):
    result = asyncio.run(server.call_tool(None, _Params("review", {"plan_text": "  "})))
    assert result.is_error is True
    assert "plan_text is required" in result.content[0].text

# ── fleet_lib discovery: the four supported layouts (ADV-15324-1) ──────────────
# The import of fleet_lib.models is load-bearing: if the discovered dir is wrong
# the server falls back to a bare env var and finally SystemExit. These tests pin
# the four-candidate contract so the discovery is not an unverified claim.

def test_fleet_lib_candidates_cover_both_layouts(server):
    dirs = server._fleet_lib_candidates("/repo/mcp-servers", "/repo")
    assert dirs == (
        "/repo/mcp-servers/fleet_lib",   # beside the server
        "/repo/fleet_lib",               # co-located at the root
        "/repo/ops/scripts/fleet_lib",   # checkout layout
        "/repo/scripts/fleet_lib",       # post-deploy (flattened) layout
    )


@pytest.mark.parametrize("present", [0, 1, 2, 3])
def test_first_existing_picks_each_layout(server, present):
    dirs = server._fleet_lib_candidates("/repo/mcp-servers", "/repo")
    assert server._first_existing(dirs, lambda p: p == dirs[present]) == dirs[present]


def test_first_existing_prefers_the_earliest_present_candidate(server):
    dirs = server._fleet_lib_candidates("/repo/mcp-servers", "/repo")
    assert server._first_existing(dirs, lambda p: True) == dirs[0]


def test_first_existing_is_none_when_no_layout_is_present(server):
    dirs = server._fleet_lib_candidates("/repo/mcp-servers", "/repo")
    assert server._first_existing(dirs, lambda p: False) is None


def test_this_checkout_uses_the_ops_scripts_layout(server):
    """The live tree resolves via the third candidate, and the import succeeded."""
    dirs = server._FLEET_LIB_DIRS
    assert server._first_existing(dirs) == dirs[2]
    assert server.DEFAULT_MODEL.strip()
