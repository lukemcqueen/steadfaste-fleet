# Pre-existing failure evidence: test_enforcer_yaml_compat.py at RS1 base

**Task:** 2ff274a2 (S2c residue shrink, RS1) — evidence for finding ADV-15615-2
**Date:** 2026-12-11
**Base commit:** 7cdb7108 (RS1's parent — the enforcer BEFORE the PII hoist)
**Method:** `git worktree add /tmp/wt-yaml-base 7cdb7108`, then ran the suite in
the worktree with the same pytest binary used for RS1's own runs
(`<HOME>/.hermes/tools/pytest-venv/bin/pytest` — the fleet's isolated venv).

## Command

```bash
cd /tmp/wt-yaml-base
<HOME>/.hermes/tools/pytest-venv/bin/pytest tests/test_enforcer_yaml_compat.py -q --tb=short
```

## Result (rc=1)

```
tests/test_enforcer_yaml_compat.py FsssF..s..                            [100%]

=================================== FAILURES ===================================
_______________ test_parses_manifest_with_pyyaml_when_available ________________
tests/test_enforcer_yaml_compat.py:55: in test_parses_manifest_with_pyyaml_when_available
    assert manifest["blocking"] == ["always-task-start"]
           ^^^^^^^^^^^^^^^^^^^^
E   KeyError: 'blocking'
FAILED tests/test_enforcer_yaml_compat.py::test_parses_manifest_with_pyyaml_when_available
FAILED tests/test_enforcer_yaml_compat.py::test_parse_failure_propagates_so_the_caller_can_log_it
============== 2 failed, 4 passed, 4 skipped, 1 warning in 0.91s ==============
```

## Conclusion

The same 2 tests fail on the pre-hoist enforcer (RS1's parent commit), with the
same `KeyError: 'blocking'` — the test's manifest fixture is parsed without the
key the assertion expects. This is a pre-existing suite issue (test-vs-manifest
drift), NOT a regression of RS1: RS1 removed PII regexes from the enforcer and
cannot affect YAML manifest parsing. The failure is reproduced identically at
the base, so the "not caused by RS1" claim is supported by a committed record.
