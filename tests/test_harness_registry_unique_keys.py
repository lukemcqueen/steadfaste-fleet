"""The harness registry is a single source: a repeated mapping key is an error.

Plain YAML keeps the last of two equal keys and silently drops the first. The
codex entry carried `governance:` and `skills:` twice under `capabilities:`;
the earlier blocks read as live in the file and were never loaded. The
generator's loader now refuses that, and `generate-harnesses.py --check` (run
by tests/test_context_harnesses.py and the doctor) is where it is enforced.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
GEN = REPO / "ops" / "install" / "harnesses" / "generate-harnesses.py"


def _gen():
    spec = importlib.util.spec_from_file_location("generate_harnesses_under_test", GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load(text: str):
    return _gen().load_unique(text)


def test_known_bad_duplicate_nested_key_is_refused_with_both_lines():
    bad = (
        "harnesses:\n"
        "  - name: x\n"
        "    capabilities:\n"
        "      governance:\n"
        "        adapter: one\n"
        "      skills:\n"
        "        adapter: deploy\n"
        "      governance:\n"
        "        adapter: two\n"
    )
    with pytest.raises(yaml.YAMLError) as exc:
        _load(bad)
    msg = str(exc.value)
    assert "duplicate key 'governance'" in msg
    assert "first at line 4" in msg and "again at line 8" in msg
    # The defect this guards: the stock loader accepts it and keeps only the last.
    assert yaml.safe_load(bad)["harnesses"][0]["capabilities"]["governance"]["adapter"] == "two"


def test_known_bad_duplicate_top_level_key_is_refused():
    with pytest.raises(yaml.YAMLError):
        _load("harnesses: []\nharnesses: [1]\n")


def test_same_key_in_sibling_mappings_and_merge_keys_are_fine():
    ok = (
        "base: &b {adapter: mcp}\n"
        "a: {<<: *b, name: a}\n"
        "c: {<<: *b, name: c}\n"
    )
    data = _load(ok)
    assert data["a"]["adapter"] == "mcp" and data["c"]["name"] == "c"


def test_the_committed_registry_has_no_duplicate_keys():
    r = subprocess.run([sys.executable, str(GEN), "--check"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_generator_reports_a_duplicate_as_one_actionable_message(tmp_path, monkeypatch):
    mod = _gen()
    reg = tmp_path / "registry.yaml"
    reg.write_text("harnesses:\n  - name: x\n    layer: mcp\n    layer: none\n")
    monkeypatch.setattr(mod, "REGISTRY", reg)
    with pytest.raises(SystemExit) as exc:
        mod.load_registry()
    assert exc.value.code == 1
