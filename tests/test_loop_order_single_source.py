"""The governed-change loop order is written once (AGENTS.md "Governed Change — the
Happy Path"). RULE 1, RULE 2, the Loop Governance section and CLAUDE.md point to it;
none restates the sequence, and the retired `cache_search` step is not in it."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _flat(text):
    return re.sub(r"\s+", " ", text)


def _agents():
    return _flat((ROOT / "AGENTS.md").read_text(encoding="utf-8"))


def _claude():
    return _flat((ROOT / "CLAUDE.md").read_text(encoding="utf-8"))


def count_orders(text):
    """Count restatements of the loop order (begin_change then end_change, joined by arrows)."""
    return len(re.findall(r"begin_change`?\s*→[^.\n]{0,120}?end_change", text))


def test_agents_has_no_restated_order_outside_happy_path():
    t = _agents()
    assert count_orders(t) == 0, "loop order restated in prose; link the Happy Path instead"


def test_happy_path_block_is_the_one_source():
    raw = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    block = raw.split("## Governed Change — the Happy Path", 1)[1].split("\n## ", 1)[0]
    assert "begin_change" in block and "end_change" in block


def test_cache_search_is_not_in_the_mandatory_loop():
    assert "cache_search" not in _agents()


def test_claude_md_links_instead_of_restating():
    t = _claude()
    assert count_orders(t) == 0
    assert "Happy Path" in t


def test_known_bad_restatement_is_counted():
    assert count_orders("Every change: `begin_change` → work → `end_change` → push") == 1
    assert count_orders("see the Happy Path") == 0


if __name__ == "__main__":
    import sys
    fails = 0
    for n, f in sorted(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f(); print("ok  ", n)
            except AssertionError as e:
                fails += 1; print("FAIL", n, e)
    sys.exit(1 if fails else 0)
