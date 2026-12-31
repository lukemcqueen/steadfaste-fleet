# Codex bulk review rollout evidence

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

Cycle 18717 governs the subsequent exact verdict and receipt fixes.
Fleet's landing workflow requires the current revision's review and test
receipts and runs its deployment checks.

**Rollout verification is pending.** This record is a pre-landing reproduction.
The landing job and its receipt and deployment checks will determine the
status of the actual landed revision after the pre-landing gates pass.
