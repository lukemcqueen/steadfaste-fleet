# units/2 per-host verification — fleet_doctor stale-units exempt set (2026-12-04)

Commit under test: `4ca0c1ac` "fix(doctor): canonical per-role stale-units exempt set"
(role-conditional CANONICAL_USER_UNITS; `steadfaste-fleet-langfuse.service` removed).
Deployed to all hosts via `fleet-dogfood.sh --force` (DOGFOOD PASSED) before push.

## Method
EXEC dispatch of `fleet-doctor.py --quiet` to each surveyed host via bus
(correlation ids below), 6-checkpoint verified: send -> consume -> process ->
respond (EXEC_RESULT in archives) -> read -> inbox-verify (read directly from
bus.archives, matching on correlation_id + subject == EXEC_RESULT + real
exit_code; self-forwarder copies with exit=-1 "No command specified" excluded
per known pitfall).

## Results — "Systemd stale units" row (the check under test)

| host    | corr                       | from  | exit | Systemd stale units | Overall |
|---------|----------------------------|-------|------|---------------------|---------|
| esther  | exec-56e41cd4ca7d (self)   | esther| 1    | PASS (deployed path)| WARNING 546 pass · 4 warn · 0 fail · 1 info |
| joseph  | units2-joseph-20261204     | joseph| 2    | PASS                | FAILING 519 pass · 5 warn · 13 fail · 4 info (pre-existing, non-unit checks; 3 undisposed) |
| kustos  | units2-kustos-20261204     | kustos| 1    | PASS                | WARNING 528 pass · 5 warn · 0 fail · 2 info |
| moses   | units2-moses-20261204b     | moses | 1    | PASS                | WARNING 543 pass · 7 warn · 0 fail · 9 info · 3 undisposed |

## Verdict
The stale-units check reads PASS on all four surveyed hosts with the new
canonical per-role exempt set. No false positives (no legitimately-running
unit reported stale) and no false negatives (langfuse service correctly not
exempted; orchestrator-only units not exempted on server roles — covered by
the committed 9-test suite `tests/test_doctor_stale_units.py`).

joseph's overall FAILING (exit 2) is pre-existing and unrelated to this
change: 13 fails are other checks (e.g. MCP-server probe noise in stderr),
not the stale-units row. Noted for follow-up; not caused by units/2.
