"""A deletion-only commit must not abort the hook on unset report variables.

The scoring block is skipped when nothing scoreable is staged; the report lines
after the gates read SCORE_OUTPUT/TASK_ID/PASS_PCT/MEASURE_WARN under `set -u`.
This pins that each is defaulted BEFORE the conditional that may skip it.
"""
import re
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "ops/scripts/pre-commit-score"
GUARD = 'if [[ -n "$STAGED_FILES" ]]; then'
NAMES = ("SCORE_OUTPUT", "TASK_ID", "PASS_PCT", "MEASURE_WARN")


def _before_guard(text):
    i = text.index(GUARD)
    return text[:i]


def test_report_vars_defaulted_before_scoring_guard():
    head = _before_guard(HOOK.read_text(encoding="utf-8"))
    for n in NAMES:
        assert re.search(rf"^{n}=", head, re.M), f"{n} not defaulted before the scoring guard"


def test_negative_control_detects_missing_default():
    head = _before_guard(HOOK.read_text(encoding="utf-8"))
    broken = re.sub(r"^TASK_ID=.*$", "", head, flags=re.M)
    assert not re.search(r"^TASK_ID=", broken, re.M)
