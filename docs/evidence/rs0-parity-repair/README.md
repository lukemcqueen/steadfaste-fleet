# RS0 — Parity Repair: discriminating hook-path tests + hermetic reload

**Task:** `7a16f8d0` (RS0 slice of S2c residue-shrink story)
**Date:** 2026-12-10 KST
**Author:** esther (orchestrator)
**Range base:** `e892241f` (HEAD before this change); commit `763857ec` carries the change

## What was wrong (F0)

The parity guard `test_readonly_parity` compared `_CONTRACT.is_readonly_command(cmd)`
against `_ENFORCER._is_readonly_terminal_command(cmd)`. But the enforcer delegates to
the same contract through `_classify_terminal` → subprocess → `loop-gov-classify.py` →
`write_class.py`. The comparison was contract-vs-contract: both sides used the same
logic, so the test could never detect drift.

## What changed

### `tests/test_write_class_parity.py`

1. **`test_readonly_parity` (tautological equality) → replaced** with
   **`test_readonly_enforcer_truth`** — drives the ENFORCER's actual decision
   path (`_is_readonly_terminal_command` → `_classify_terminal` →
   loop-gov-classify.py subprocess → contract) and asserts the ABSOLUTE
   verdict (`True`) against the corpus's known truth. Never consults
   `_CONTRACT.is_readonly_command`, so a contract mutation the enforcer fails
   to follow (wrong contract path, broken argv, misparsed verdict, dropped
   delegation) flips it red.

2. **`test_write_parity` → replaced** with **`test_write_enforcer_truth`** —
   same treatment for the write/evasion corpus: the enforcer's verdict must be
   `False` (not read-only), asserted against the corpus's known truth.

3. **Added `test_classify_cli_readonly` / `test_classify_cli_write`** — a
   separate CLI layer: runs loop-gov-classify.py directly with `--contract`
   and pins its verdicts against the corpus's known truth, independent of the
   enforcer's argv construction and verdict parsing.

4. **Added `test_hermetic_reload`** — proves the classify CLI loads the
   contract file afresh on every process (RS0 acceptance (b)):
   - Copy `write_class.py` to a scratch dir
   - Run `loop-gov-classify.py --contract <scratch>` on `'ls -la'` → baseline
     verdict: `read_only=True`
   - Mutate the scratch copy (insert `return False` at the start of
     `is_readonly_command`)
   - Run the SAME CLI again → verdict changes to `read_only=False`
   - Nothing was restarted; the file change is the only delta.

## Evidence

- **Test run:** `test-output-2026-12-10.txt` (618 passed, 0 failed, 32.65s)
- **Test output confirms:**
  - `test_hermetic_reload PASSED` — the reload test proves a contract file
    change is picked up with no restart
  - `test_readonly_enforcer_truth` / `test_write_enforcer_truth` pass across
    the full corpus through the enforcer's real delegation path
  - `test_classify_cli_readonly` / `test_classify_cli_write` pin the CLI layer
  - All other existing tests (spot checks, sanctioned, tool parity, pre-fix
    baseline) remain green

## Acceptance criteria

- ✅ (a) Drift test drives the hook's allow/deny for the full corpus and compares
     against the corpus's known truth — NOT against the contract's own function
- ✅ (b) Hermetic reload test proves a mutated contract changes the verdict with
     no restart
- ✅ (c) Both directions asserted (read-only commands return True, writes return False)
