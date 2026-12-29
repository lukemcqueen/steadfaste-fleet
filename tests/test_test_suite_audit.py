"""ops/scripts/quality/test-suite-audit.py: the periodic test review's report, and its two hard findings.

Each finding class has a known-bad case built in a temporary tree, and the real repo is held to the static check:
a new test_*.py file in which pytest collects nothing fails here.

Run: python3 -m pytest tests/test_test_suite_audit.py -q
"""
from __future__ import annotations

import importlib.util
import json
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "ops/scripts/quality/test-suite-audit.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("test_suite_audit_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    return tmp_path


BODY = """
    data = [1, 2, 3, 4]
    total = 0
    for item in data:
        total += item * 2
    doubled = [item * 2 for item in data]
    assert total == sum(doubled)
    assert len(doubled) == 4
"""


def test_a_script_style_file_is_a_zero_test_finding(tool, tmp_path):
    repo = _tree(tmp_path, {
        "tests/test_script.py": """
            def check(name, ok):
                print(name, ok)
            def main():
                check("a", True)
            if __name__ == "__main__":
                main()
        """,
        "tests/test_real.py": "def test_one():\n    assert 1 + 1 == 2\n",
        "tests/test_unittest_style.py": """
            import unittest
            class Cases(unittest.TestCase):
                def test_it(self):
                    self.assertEqual(1, 1)
        """,
        "tests/test_helper_class.py": """
            class Helper:
                def test_looks_like_one(self):
                    pass
            def test_real():
                assert Helper()
        """,
    })
    result = tool.audit(repo, {}, with_git=False)
    assert result["zero_test_files"] == ["tests/test_script.py"]
    assert result["inventory"]["tests"] == 3  # the method of a non-test class is not collected
    assert tool.hard_findings(result, set()) == ["zero-test tests/test_script.py"]
    assert tool.hard_findings(result, {("zero-test", "tests/test_script.py")}) == []


@pytest.mark.parametrize("source, never_runs", [
    ("def test_a(:\n    pass\n", True),
    ("class TestBuilt:\n    def __init__(self):\n        pass\n    def test_a(self):\n        assert 1\n", True),
    ("import pytest\npytest.skip('later', allow_module_level=True)\ndef test_a():\n    assert 1\n", True),
    ("__test__ = False\ndef test_a():\n    assert 1\n", True),
    ("import sys\nif sys.platform:\n    def test_a():\n        assert 1\n", False),
    ("from base import Shared\nclass TestHere(Shared):\n    kind = 'x'\n", False),
], ids=["does-not-parse", "class-with-constructor", "module-skip", "switched-off", "under-if", "inherited-tests"])
def test_what_pytest_never_runs_is_found_and_what_it_runs_is_not(tool, tmp_path, source, never_runs):
    repo = _tree(tmp_path, {"tests/test_x.py": source})
    assert bool(tool.audit(repo, {}, with_git=False)["zero_test_files"]) is never_runs


def test_old_durations_of_deleted_tests_and_odd_parameter_ids(tool, tmp_path):
    repo = _tree(tmp_path, {"tests/test_s.py": """
        import pytest
        @pytest.mark.slow("why")
        @pytest.mark.parametrize("x", ["a::b"])
        def test_marked(x):
            assert x
    """})
    durations = {"tests/test_s.py::test_marked[a::b]": 90.0, "tests/test_s.py::test_deleted": 90.0,
                 "tests/test_gone.py::test_y": 90.0}
    assert tool.audit(repo, durations, with_git=False)["slow_unmarked"] == []


def test_an_allow_entry_for_a_fixed_file_is_itself_a_finding(tool, tmp_path):
    repo = _tree(tmp_path, {"tests/test_real.py": "def test_one():\n    assert True\n"})
    result = tool.audit(repo, {}, with_git=False)
    assert tool.hard_findings(result, {("zero-test", "tests/test_real.py")}) == \
        ["stale-allow zero-test tests/test_real.py"]
    # without durations nothing is known about speed, so a slow-unmarked entry is not called stale
    assert tool.hard_findings(result, {("slow-unmarked", "tests/test_real.py::test_one")}) == []


def test_a_slow_test_needs_the_mark(tool, tmp_path):
    repo = _tree(tmp_path, {"tests/test_speed.py": """
        import pytest
        def test_unmarked():
            assert True
        @pytest.mark.slow("builds a container")
        def test_marked():
            assert True
        def test_fast():
            assert True
    """})
    durations = {"tests/test_speed.py::test_unmarked": 75.0, "tests/test_speed.py::test_marked": 90.0,
                 "tests/test_speed.py::test_fast": 0.01}
    result = tool.audit(repo, durations, with_git=False)
    assert result["slow_unmarked"] == ["tests/test_speed.py::test_unmarked"]
    assert tool.hard_findings(result, set()) == ["slow-unmarked tests/test_speed.py::test_unmarked"]
    assert result["slowest_files"][0] == ("tests/test_speed.py", pytest.approx(165.01))


def test_duplicates_sleeps_and_missing_assertions_are_reported(tool, tmp_path):
    helper = """
        def _load(path):
            import importlib.util
            spec = importlib.util.spec_from_file_location("m", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    """
    repo = _tree(tmp_path, {
        "tests/test_a.py": textwrap.dedent(helper) + "def test_first():" + BODY
                           + "def test_first_again():\n    'Other words.'" + BODY,
        "tests/test_b.py": textwrap.dedent(helper) + textwrap.dedent("""
            import time
            def test_waits():
                time.sleep(0.5)
            def test_differs():
                assert 2 * 2 == 4
        """),
    })
    result = tool.audit(repo, {}, with_git=False)
    assert result["duplicate_tests"] == [["tests/test_a.py::test_first", "tests/test_a.py::test_first_again"]]
    assert result["duplicate_helpers"] == [["tests/test_a.py::_load", "tests/test_b.py::_load"]]
    assert result["sleeps"] == [("tests/test_b.py", 1)]
    assert result["no_assert"] == {"tests/test_b.py": ["test_waits"]}
    report = tool.render(result, "", 5)
    assert "Duplicate test bodies (1)" in report and "No durations were found" in report


def test_the_command_line_reports_checks_and_reads_a_junit_file(tool, tmp_path, capsys):
    repo = _tree(tmp_path, {
        "tests/test_script.py": "def main():\n    return 0\n",
        "tests/sub/test_x.py": "class TestX:\n    def test_y(self):\n        assert True\n",
        "junit.xml": """
            <testsuites><testsuite>
              <testcase classname="tests.sub.test_x.TestX" name="test_y" time="2.5"/>
            </testsuite></testsuites>
        """,
    })
    assert tool.main(["--repo", str(repo), "--check"]) == 1
    assert "zero-test tests/test_script.py" in capsys.readouterr().out
    (repo / "ops").mkdir()
    (repo / "ops/test-audit-allow.txt").write_text("# why\nzero-test tests/test_script.py  # known\n")
    assert tool.main(["--repo", str(repo), "--check"]) == 0
    out = repo / "report.md"
    assert tool.main(["--repo", str(repo), "--junit", str(repo / "junit.xml"), "--out", str(out),
                      "--json", str(repo / "r.json")]) == 0
    assert "| 2.5 | `tests/sub/test_x.py::TestX::test_y` |" in out.read_text()
    assert json.loads((repo / "r.json").read_text())["inventory"]["recorded_seconds"] == 2.5
    assert tool.main(["--repo", str(tmp_path / "absent")]) == 2


def test_this_repo_has_no_unlisted_test_file_that_pytest_cannot_collect(tool):
    """A new script-style test_*.py never runs in a pytest run: write pytest tests, do not extend the allow list."""
    result = tool.audit(REPO, {}, with_git=False)
    assert tool.hard_findings(result, tool.load_allow(REPO)) == []
