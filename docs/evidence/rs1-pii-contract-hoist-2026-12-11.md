# RS1 — PII predicate hoisted into the write-class contract

**Task:** 2ff274a2 (S2c residue shrink, RS1)
**Cycle:** #15615
**Date:** 2026-12-11
**Gate:** RS0 green (commit `985b5b52` — discriminating hook-path parity + hermetic reload)

## What changed

The PII content-gate detection set moved out of the Hermes enforcer
(`plugins/governance-enforcer/__init__.py`) into the fleet-owned write-class
contract (`ops/services/fleet-governance/write_class.py`), which is the ONE
implementation per `agent-interop.md` rule 1:

- **Contract gains `pii_violation(path, content, shared=None)`** — a pure
  predicate returning a list of violation descriptions (empty = clean). It
  carries the PII regexes/digests (`_PII_EMAIL_RE`, `_PII_SENSITIVE_DIGESTS`,
  `_PII_PHONE_RE`, `_PII_UUID_RE`, `_PII_SERVER_URL_RE`, `_HOME_ABS_RE`,
  `_PUBLIC_HOST_RE`, `_PII_REPO_URL_RE`), the deny-list window scanner
  (`_pii_sensitive_hits`), the shared-surface / fleet-worktree path helpers,
  and the ~/brain exemption (`_is_brain_write`). Stdlib only (base64,
  hashlib, re, pathlib), no harness import.
- **Enforcer delegates** — `_check_pii_content_gate` now extracts the content
  and path from the tool args, loads the contract via a lazy
  `_load_contract()` (importlib, cached), and calls
  `contract.pii_violation(path, content, shared=...)`. `skill_manage` passes
  `shared=True` (it always targets ~/.hermes/skills); write_file/patch pass
  `shared=None` and the contract derives the surface from the path. The
  block-message renderer (`_pii_block_message`) stays in the enforcer — it is
  hook presentation, not classification. All inline PII regexes/constants are
  REMOVED from the enforcer (was 405 lines; dead code eliminated).
- **Tests re-pointed at the contract** — `test_enforcer_pii_gate.py` patches
  the contract's digests and injects it into the enforcer's module cache
  (`_CONTRACT_MOD`) so the synthetic-denylist and brain-exemption tests
  exercise the ACTIVE path; `test_pii_denylist_surface_guard.py` reads its
  source-of-truth digests from the contract.
- **New hermetic reload test** — `test_hermetic_reload_pii_predicate` copies
  write_class.py to scratch, asserts the real contract flags a non-placeholder
  email on a shared path, mutates the copy's email regex to never-match, and
  asserts the SAME content passes — with nothing restarted. Output:
  `PII BASELINE: violation=True  MUTATED: violation=False  RELOAD: PASS (no restart)`.

## Evidence (all measured this session, same range)

- `pytest tests/test_enforcer_pii_gate.py` → **49 passed** (all prior fixtures
  yield IDENTICAL allow/deny through the hook path, both directions).
- `pytest tests/test_write_class_parity.py` → **619 passed** (618 prior + the
  new hermetic PII reload test).
- `pytest tests/test_pii_denylist_surface_guard.py
  tests/test_pii_gate_evidence.py` → **5 passed**.
- Enforcer-related suites (`test_enforcer_brain_write_exempt`,
  `test_enforcer_hook_truth_and_reload`, `test_enforcer_mycortex_readonly`,
  `test_enforcer_plan_review_carveout`, `test_enforcer_recovery_lane_frozen`,
  `test_enforcer_reload_hermetic`, `test_enforcer_tmp_cleanup`,
  `test_doctor_stale_enforcer`) → **240 passed, 4 skipped**; the 2
  `test_enforcer_yaml_compat` failures are PRE-EXISTING — reproduced at the
  base commit 7cdb7108 in a worktree, captured in
  `docs/evidence/yaml-compat-base-failure-2026-12-11.md` (`KeyError:
  'blocking'`, test-vs-manifest drift, unrelated to the PII hoist).
- Live hook-path probe (enforcer imported as the plugin loads it) — all
  asserted in-session, outcomes inline: clean→pass, shared email→block,
  phone→block, non-shared email→pass, skill_manage email→block, deny-list
  identifier on home path→block, brain write with public surname→pass
  (`python3` probe over `_check_pii_content_gate`, rc=0,
  `ALL END-TO-END HOOK GATE TESTS PASSED`).

## Contract load/raise failure FAILS CLOSED; malformed content is treated as clean

`pii_violation` is a pure predicate: on malformed input it returns an empty
list (no violation) — a malformed arg is treated as clean, which is acceptable
because the gate's job is to catch PII the agent intends to write, and an empty
content string is not PII. The enforcer gate is the fail-closed layer for
CANT-CHECK states: when the contract **cannot load** or its predicate **raises**,
the gate now BLOCKS the write with a message naming the operator remedy
(`fleet-update.sh` or fix the deployed contract copy) instead of silently
passing — proven by `test_missing_contract_blocks_the_write_fail_closed` and
`test_raising_contract_blocks_the_write_fail_closed` in
`tests/test_enforcer_pii_gate.py`. This restores the fail-closed property the
inline gate had by construction (no load-failure mode existed), which the
initial delegation had regressed to fail-open (finding ADV-15615-1).

## Deny-list parity with the pre-hoist enforcer (ADV-15615-2)

The digest set is a byte-identical HOIST, not a new addition:
`test_pii_digest_set_matches_the_pre_hoist_enforcer` extracts the digest
strings from the base enforcer (`7cdb7108:plugins/governance-enforcer/__init__.py`)
and asserts they equal the contract's set. The WAN-address digest and its
comment pre-exist at the base (lines 2378/2383 of that blob) and were moved
verbatim; the low-entropy-hash design is pre-existing
(`docs/design/pii-denylist-digests.md`), unchanged by this range. The
unsalted-hash exposure concern is noted as a Known limit, not a regression of
this hoist.

## Bounds

- This range changes esther's repo files only; no other host is claimed.
- The `config/router-models.json` working-tree modification seen alongside
  (model-order refresh from the routing pipeline) is NOT part of this change
  and was not committed with it.
