"""The agent instructions say: run the tests the change needs, not the full suite by habit.

AGENTS.md, the seeded AGENTS.md template, the change-checklist template and the
execute-right skill each once told agents to run everything, against AGENTS.md
"Run the Tests the Change Needs". This keeps that wording out.
"""
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DOCS = [
    "AGENTS.md",
    "docs/templates/AGENTS.seed.md",
    "docs/templates/skills/change-checklist/SKILL.md",
    "skills/software-development/execute-right/SKILL.md",
]
FULL_BY_DEFAULT = re.compile(
    r"pytest tests/?(?=[\s`]|$)"  # the whole directory, not one file
    r"|\bsuite runs 0 failures"
    r"|\brun (?:the )?full test suite"
    r"|specific test \+ full suite",
    re.IGNORECASE,
)


@pytest.mark.parametrize("doc", DOCS)
def test_doc_asks_for_targeted_tests(doc):
    text = (REPO / doc).read_text(encoding="utf-8")
    assert "fleet-test.sh" in text, f"{doc} does not name the targeted runner"
    found = FULL_BY_DEFAULT.search(text)
    assert not found, f"{doc} tells agents to run the full suite: {found.group(0)!r}"


@pytest.mark.parametrize(
    "bad",
    [
        "`~/.steadfaste-fleet/venv/bin/python -m pytest tests/ -q`",
        "suite runs 0 failures before `end_change()`",
        "- [ ] Run full test suite (`pytest tests/ -x --tb=short`)",
        "verify GREEN (specific test + full suite, no",
    ],
)
def test_known_bad_wording_is_caught(bad):
    assert FULL_BY_DEFAULT.search(bad)


def test_single_file_run_is_allowed():
    assert not FULL_BY_DEFAULT.search("python -m pytest tests/<file> -q")
