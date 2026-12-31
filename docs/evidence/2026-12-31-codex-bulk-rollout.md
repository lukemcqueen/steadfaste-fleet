# Codex bulk review reproduction and acceptance checks

The Fleet selector ran the full suite at `cf74d4b73` and reported 13 failures,
9,231 passes, and 43 skips. A focused run at base `821488db9` under the same
restricted tool search path reproduced all 13 failure IDs. Restoring the host's
normal tool search path made the same 13 tests pass at the same base. The tests
exercise PDF tooling, provider policy, deployed skill assets, and briefing and
closure evidence. They do not isolate a regression from this change.

To repeat the focused comparison, run these node IDs with the Fleet Python at
`821488db9`, first with the restricted search path and then with the regular
host toolchain on the search path.

- Restricted run used `PATH=/usr/bin:/bin:/usr/sbin:/sbin`. Its log is
  `/private/tmp/fleet-codex-base-evidence-restricted.log`.
- Normal run prepended the Fleet virtual environment, Hermes and local CLI
  directories, Homebrew PostgreSQL and Homebrew tool directories, and
  `/usr/local/bin` to the restricted path. Its log is
  `/private/tmp/fleet-codex-base-evidence-normal.log`.
- The original candidate output is
  `/private/tmp/fleet-codex-cf74d4b73-tests.log`.

```sh
"$FLEET_PYTHON" -m pytest -q \
  tests/test_briefing_verification_1012.py::test_pdf_urls_are_not_hyphen_corrupted \
  tests/test_briefing_verification_1012.py::test_every_md_url_survives_into_the_pdf \
  tests/test_provider_policy.py::test_cli_exit_code_contract \
  tests/test_skill_root_assets_deploy.py::test_skill_root_assets_are_deployed \
  tests/test_skill_root_assets_deploy.py::test_the_directory_shapes_that_already_worked_still_work \
  tests/test_verify_briefing.py::TestRealArtifacts::test_delivered_binaries_carry_text \
  tests/test_write_closure_note.py::TestMain::test_does_not_raise_when_artifacts_absent \
  tests/test_write_closure_note.py::TestMain::test_writes_note_with_provenance_and_checker_output \
  tests/test_write_cycle_evidence.py::TestMain::test_reports_missing_artifact_as_missing \
  tests/test_write_cycle_evidence.py::TestMain::test_writes_pack_for_real_artifacts \
  tests/test_write_cycle_evidence.py::TestRedaction::test_the_emitted_command_still_names_the_interpreter_used \
  tests/test_write_cycle_evidence.py::TestRedaction::test_the_written_pack_carries_no_absolute_home_path \
  tests/test_write_test_results.py::TestMain::test_records_real_results_and_summary
```

The bulk change introduced two failures in the end-to-end eval stub, which
still returned individual verdicts, and one failure in the timeout diagnostic.
The failing tests are
`test_llm_backend_reviews_through_the_stub_and_closes_clean`,
`test_a_blocking_finding_refuses_the_close_and_is_counted`, and
`test_timed_out_calls_are_not_reported_as_nothing_eligible`. Commits
`5f120379d` and `ce8b1ea88` fixed them. A full Fleet selector run at
`ce8b1ea88` recorded 9,265 passed, 41 skipped, and 17 subtests passed. Its
receipt applies to that tested revision.
The selector output is `/private/tmp/fleet-codex-ce8b1ea88-final-tests.log`.
The mirrored Fleet test receipt is `20261231T065931-68652.json`.

## Exact review checks

The committed live compatibility check runs a harmless turn through the actual
Codex app-server isolation handshake and checks the response and measured usage.
`TestExchange` separately verifies that Fleet refuses to send a prompt if the
handshake does not confirm isolation.

```sh
FLEET_CODEX_REVIEWER_SMOKE=1 "$FLEET_PYTHON" -m pytest -q \
  tests/test_codex_reviewer.py::LiveIsolationTests \
  tests/test_codex_rpc.py::TestExchange
```

The run against Codex CLI 0.180.0 passed all eight selected tests. Its log is
`/private/tmp/fleet-path-codex-isolation-live.log`.

Bulk review leaves binary and oversized paths explicitly uncovered until an
exact-content review path can handle them. The real Git tests
`test_real_git_binary_diff_cannot_earn_a_text_receipt` and
`test_git_patch_capture_stops_at_the_file_limit_and_reaps_the_child` verify
both boundaries. A pending response lets active sessions earn verdicts for
their own paths before close. The test
`test_bulk_receipt_incorporates_peer_verdicts_without_requesting_peer_files`
exercises both owners completing exact coverage from the same stored verdicts.

## Shared automation regression checks

The focused run used for commit `9c10f015b` reported 67 passes.
`/private/tmp/fleet-path-automatic-shared-focused.log` records the result
and the Fleet receipt named `20261231T082023-53967.json`. The pre-commit
run at that commit completed its normal syntax, self-test, and adversarial checks.

```sh
"$FLEET_PYTHON" -m pytest -q \
  tests/test_bulk_blob_reviews.py \
  tests/test_rereview_clears_stale_blob_verdicts.py \
  tests/test_close_budget_bounds.py \
  tests/test_fleet_land.py::test_landing_records_exact_deployment_evidence_and_sweep_retries_pending \
  tests/test_verify_landed.py \
  tests/test_test_select.py::test_fleet_test_restores_installed_tools_for_agents_with_a_minimal_path \
  tests/test_skill_drift_parity.py
```

The follow-up at `c923c7c480660c0e46910e09cc4ee9c55883b140` verifies the
pre-push and post-push interruption cases, a killed deployment job, and
the earliest lookups in the close deadline. The Fleet interpreter was
used with the normal installed toolchain search path from the baseline
comparison. The exact command reported 92 passes in
`/private/tmp/fleet-path-landing-timeout-final-focused.log`, test
receipt `20261231T082942-3231.json`. The commit hook result is recorded in
`/private/tmp/fleet-path-landing-timeout-commit.log`.

```sh
"$FLEET_PYTHON" -m pytest -q \
  tests/test_bulk_blob_reviews.py \
  tests/test_close_budget_bounds.py \
  tests/test_review_convergence.py \
  tests/test_perblob_zero_work_is_engine_condition.py \
  tests/test_fleet_land.py::test_landing_records_exact_deployment_evidence_and_sweep_retries_pending \
  tests/test_fleet_land.py::test_unpushed_attempt_without_a_ready_branch_does_not_schedule_forever
```

The landing worker saves the deployed map in its push journal before the
pre-push hook can update it. Interrupted pushes resume from that journal. A
new push carries forward the snapshots from earlier unresolved landings.
Verification compares those snapshots with the current map to check removed,
added, and reassigned destinations, including when the source is unchanged in Git.
The push-hook fixture overwrites the live map to exercise this ordering.

The focused run for the changes committed at `f094cd1ad` passed 56 tests.
Fleet recorded the tested content in receipt `20261231T100459-63121.json`.
Run those checks with the Fleet interpreter and the installed toolchain on
the search path:

```sh
"$FLEET_PYTHON" -m pytest -q \
  tests/test_bulk_blob_reviews.py \
  tests/test_fleet_land.py::test_same_tip_retries_keep_each_changed_pre_push_map \
  tests/test_fleet_land.py::test_landing_records_exact_deployment_evidence_and_sweep_retries_pending \
  tests/test_fleet_land.py::test_later_push_resolves_the_earlier_pending_deployment
```

Fleet keeps the full test receipt and post-push deployment verification
record tied to the final landing revision.

## Combined acceptance history

The first complete combined run at `16a868d9a995ee8bc320323331734d734737fef2`
reported three closeout failures, 9,405 passes, 41 skips, and 30 passing subtests.
The same three cases passed on base `821488db93a9dd08c51491af84dca7aa7c0ea7d7`.
The fixes record the opening commit of each cycle and give the two closeout
fixtures their own checkout explicitly.

The next full run exited 0 with 9,412 passes, 41 skips, and 30 passing
subtests. Fleet verified the following clean-tree receipt with
`test-receipt-check.py --need-full`.

| Field | Value |
| --- | --- |
| Tested commit | `f4827d84feda3f13297878b5135dab31081bb1be` |
| Tested tree | `a9d601ad978031b7a44b602c9612c04138d7b730` |
| Base | `821488db93a9dd08c51491af84dca7aa7c0ea7d7` |
| Receipt | `20261231T122133-46205.json` |

These measurements describe the revisions in the table. The landing gate
checks the actual candidate against its runtime receipt. The deployment
record identifies the remote tip and the result of installed-file verification.
