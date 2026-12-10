"""A server older than its file must refuse begin_change rather than drop a new argument."""
from __future__ import annotations

import importlib.util
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "mcp-servers" / "loop-gov-mcp.py"


def _server():
    spec = importlib.util.spec_from_file_location("loop_gov_stale_t", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_it_reads_the_declared_parameters_from_source():
    assert {"task_id", "description", "repo_path"} <= _server()._begin_change_params(SOURCE)


def test_a_new_parameter_on_disk_is_refused_and_a_current_server_is_not(tmp_path):
    server = _server()
    refusal, params = server._stale_begin_change_refusal, server._begin_change_params(SOURCE)
    assert refusal(params, SOURCE) is None
    text = refusal(params - {"repo_path"}, SOURCE)
    assert "repo_path" in text and "/mcp" in text
    broken = tmp_path / "x.py"
    broken.write_text("def (")
    assert refusal(params, broken) is None  # cannot tell: the doctor still reports staleness


def test_call_tool_applies_it_to_begin_change():
    assert "_stale_begin_change_refusal(_LOADED_BEGIN_PARAMS, Path(__file__))" in SOURCE.read_text()
