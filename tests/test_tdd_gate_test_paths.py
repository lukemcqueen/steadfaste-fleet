"""The pre-commit TDD gate knows a test file when it sees one, wherever a project keeps its tests.

Known-bad case (2026-12-24, rgm-website): `apps/web/tests_unit/editor-loss.test.tsx` was staged beside new
code and the commit was refused as "new production code without a test". Two patterns disagreed: the one
that drops test files from the new-code list accepted `*.test.*` names, the one that looks for a staged
test accepted only `test_*`/`*_test` with six extensions, and neither knew a folder called `tests_unit`.

The gate now asks ONE question, `_tdd_is_test_path`, in all three places. The block is run here exactly
as the hook holds it (cut out between its markers), and one check reads the hook to see that no second
pattern is left beside it.
"""
import re
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "pre-commit-score"


def _block():
    text = HOOK.read_text()
    m = re.search(r"^# BEGIN tdd-test-path$(.*?)^# END tdd-test-path$", text, re.S | re.M)
    assert m, "the hook no longer holds the tdd-test-path block"
    return m.group(1)


def _is_test(path):
    script = _block() + '\n_tdd_is_test_path "$1" && echo test || echo code\n'
    r = subprocess.run(["bash", "-c", script, "probe", path], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip() == "test"


@pytest.mark.parametrize("path", [
    "apps/web/tests_unit/editor-loss.test.tsx",   # the refused commit
    "apps/web/tests_unit/helpers.ts",             # the folder alone is enough
    "apps/web/src/editor-loss.test.tsx",          # the name alone is enough
    "src/Button.spec.jsx",
    "pkg/store_test.go",
    "tests/test_a.py",
    "test/a.rb",
    "spec/models/user_spec.rb",
    "specs/models/user_spec.rb",                  # by its name, not by the folder
    "app/__tests__/a.js",
    "app/__test__/a.js",
    "services/api/integration_tests/flow.py",
    "services/api/unit-tests/flow.py",
    "tests-e2e/login.ts",
    "Tests/TestA.py",                             # case does not matter
    "test_a.py",
])
def test_a_test_file_is_a_test(path):
    assert _is_test(path), path


@pytest.mark.parametrize("path", [
    "apps/web/src/editor.tsx",
    "src/contest/results.py",        # "test" inside a word names no test folder
    "src/latest/a.py",
    "src/attestation.py",
    "src/protest_utils/a.py",
    "docs/notes.test.md",            # a test NAME counts only on a code file
    "src/testing.py",
    "src/spectrum.py",
    "specs/feature.md",              # a folder of design documents is no test folder
    "specs/api/schema.py",
])
def test_production_code_is_not_a_test(path):
    assert not _is_test(path), path


def test_the_gate_asks_that_one_question_everywhere():
    """A second, narrower pattern beside the function is how the two halves came to disagree."""
    text = HOOK.read_text()
    start = text.index("# ── TDD Iron-Law gate")
    gate = text[start:text.index("TDD IRON LAW VIOLATION", start)]
    assert gate.count("_tdd_is_test_path") >= 4, "definition + new-code filter + repo check + staged check"
    leftovers = [ln for ln in gate.split("# END tdd-test-path")[1].splitlines()
                 if "grep" in ln and re.search(r"tests\?|_test|spec", ln)]
    assert not leftovers, leftovers
