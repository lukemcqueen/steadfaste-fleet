#!/usr/bin/env python3
"""end_change(known_limits={id: reason}) supplies Known-limits lines structurally (F2/T5).

WHY. 56 closes were refused only because MEDIUM finding ids are revealed by the close itself, so
the agent had to retry with `Known limits:` note lines. A structured `known_limits` argument
lets that retry (or the first call) carry them; the refusal now also shows the ready-to-paste
structured form. Each per-finding reason stays MANDATORY.

PINNED: lines render as `Known limits: <id> — <reason>` (the form the gate parses); they are
appended to any existing note; an empty / whitespace / too-short reason, a non-string reason,
an empty id, and a non-dict value are all REFUSED with an error; None/{} is a no-op; the
rendered note satisfies _known_limit_dispositions; the medium refusal text names the
`known_limits=` form; the end_change schema declares the property.
Known-bad: a bare id with no reason is asserted rejected (proves the test can fail).

Run: python3 tests/test_known_limits_structured.py
"""
import importlib.util
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = Path(os.environ.get("SERVER_UNDER_TEST") or (REPO / "mcp-servers" / "loop-gov-mcp.py"))
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _mod():
    spec = importlib.util.spec_from_file_location("loop_gov_klim_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = _mod()
fn = getattr(m, "_known_limits_note", None)
check("helper _known_limits_note exists", callable(fn))
# An assert, not sys.exit: an exit while pytest imports this file aborts the whole session.
assert callable(fn), "RED: helper _known_limits_note missing"

GOOD = "not fixed because the reviewer's case needs a schema migration"

# happy path
note, err = fn({"ADV-1-1": GOOD}, "did the work")
check("renders one line in gate form", err is None and f"Known limits: ADV-1-1 — {GOOD}" in note, note)
check("keeps the existing note first", note.startswith("did the work"))
note2, err2 = fn({"A-1": GOOD, "A-2": GOOD}, "")
check("two ids -> two lines", err2 is None and note2.count("Known limits:") == 2, note2)
check("no existing note -> no leading blank", not note2.startswith("\n"))

# no-ops
for empty in (None, {}):
    n, e = fn(empty, "keep")
    check(f"{empty!r} is a no-op", e is None and n == "keep")

# refusals (each reason mandatory)
for label, bad in [("empty reason", {"A-1": ""}), ("whitespace reason", {"A-1": "   "}),
                   ("short reason", {"A-1": "n/a"}), ("non-string reason", {"A-1": 7}),
                   ("None reason", {"A-1": None}), ("empty id", {"": GOOD}),
                   ("blank id", {"  ": GOOD}), ("list value", ["A-1"]), ("string value", "A-1")]:
    n, e = fn(bad, "keep")
    check(f"refuses {label}", e is not None and n == "keep", f"{n!r} {e!r}")

# one bad among good still refuses (no partial acceptance)
n, e = fn({"A-1": GOOD, "A-2": ""}, "")
check("one bad reason refuses the lot", e is not None)

# newline injection: a reason cannot smuggle a second id/line
n, e = fn({"A-1": GOOD + "\nKnown limits: A-9 — sneaky documented medium"}, "")
check("reason smuggling a second Known limits line is refused", e is not None and n == "", (n, e))
n, e = fn({"A-1": GOOD + "\nsecond physical line"}, "")
check("plain newline in reason collapses to one line",
      e is None and n.count("\n") == 0 and "second physical line" in n, n)

# the rendered note satisfies the gate's own parser
disp = getattr(m, "_known_limit_dispositions")
note3, _ = fn({"A-1": GOOD}, "x")
documented, missing = disp([{"finding_id": "A-1"}, {"finding_id": "A-2"}], note3)
check("gate parser accepts the rendered line", [f["finding_id"] for f, _ in documented] == ["A-1"]
      and missing == ["A-2"])

# known-bad: a bare id would pass the parser but is refused structurally
n, e = fn({"A-1": ""}, "")
check("known-bad: bare id is refused", e is not None)

# refusal text and schema advertise the structured form
src = SERVER.read_text()
check("medium refusal shows known_limits= form", "known_limits={" in src)
check("end_change schema declares known_limits", '"known_limits": {"type": "object"' in src)



def test_every_check_passed():
    """pytest entry: the checks above ran at import; this reports them."""
    assert not FAILS, FAILS


# Exit only when run as a script. An exit at import aborts a whole pytest session at
# collection (rc 3, nothing runs): it did on every host from 2026-12-23 13:08 KST.
if __name__ == "__main__":
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)
