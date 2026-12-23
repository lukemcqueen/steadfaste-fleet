#!/usr/bin/env python3
"""The review convergence + Known-limits policy has ONE source (review finding F16).

AGENTS.md Rule 30 is the canonical text. Every other place links to it, so the policy cannot drift
into contradictory copies. The MUST content is asserted to still be there: deduplicating must never
lose a rule.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
def _flat(text: str) -> str:
    """Line wraps must not hide a copy: 'ONE review round\\n by default' is still the phrase."""
    return " ".join(text.split())


AGENTS = _flat((REPO / "AGENTS.md").read_text(encoding="utf-8"))
CLAUDE = _flat((REPO / "CLAUDE.md").read_text(encoding="utf-8"))

CONVERGENCE = "ONE review round by default"
KNOWN_LIMITS_FORM = "Known limits: <finding_id> — <reason>"


def _rule_30(text: str) -> str:
    m = re.search(r"30\. \*\*Independent review before user submission.*?(?= 31\. )", text, re.S)
    assert m, "AGENTS.md Rule 30 not found"
    return m.group(0)


def test_the_convergence_text_exists_exactly_once_in_agents_md():
    assert AGENTS.count(CONVERGENCE) == 1


def test_that_one_copy_is_rule_30_and_keeps_every_must():
    rule = _rule_30(AGENTS)
    assert CONVERGENCE in rule
    for must in ("fix critical/high only", "at most one delta `--re-review`",
                 KNOWN_LIMITS_FORM, "MUST be documented", "in doubt, SKIP the review"):
        assert must in rule, must


def test_claude_md_links_to_the_policy_instead_of_restating_it():
    assert CONVERGENCE not in CLAUDE
    assert KNOWN_LIMITS_FORM not in CLAUDE
    assert re.search(r"AGENTS\.md[^\n]*Rule 30", CLAUDE), "CLAUDE.md must point at AGENTS.md Rule 30"


def test_known_bad_a_wrapped_copy_is_still_seen():
    """The check must be able to fail: a copy wrapped across lines (as CLAUDE.md had it) is found."""
    wrapped = _flat("**Convergence:** ONE review round\n    by default; fix critical/high only")
    assert CONVERGENCE in wrapped
    assert _flat(AGENTS + " ONE review round\n by default").count(CONVERGENCE) == AGENTS.count(CONVERGENCE) + 1
