"""The shell test files of this directory that nothing else runs, each as one test (2026-12-29).

pytest collects no .sh file and no workflow names these, so they ran only when somebody remembered. Each runs with a
throwaway HOME (tests/plugins/script_checks.py). A shell suite that needs docker or a live service does not belong here.
"""
from pathlib import Path

import pytest
from script_checks import assert_script_passes

HERE = Path(__file__).resolve().parent


@pytest.mark.parametrize("name", [
    "test-register-guard.sh",
    "test_consolidate_env_dualspell.sh",
    "test_deepseek_mcp_tls.sh",
    "test_fleet_bus_remediate.sh",
    "test_fleet_launcher_resolution.sh",
    "test_fleet_set_origin.sh",
    "test_fleet_update_unlock_surfaces_error.sh",
    "test_pi_registration_installer.sh",
    "test_pre_commit_score_dogfood.sh",
    "test_shell_status_capture.sh",
])
def test_shell_suite_passes(name):
    assert_script_passes(HERE / name)


def test_known_bad_a_failing_or_silent_script_is_not_a_pass(tmp_path):
    bad = tmp_path / "bad.sh"
    bad.write_text("echo FAIL one; exit 1\n")
    with pytest.raises(AssertionError, match="FAIL one"):
        assert_script_passes(bad)
    bad.write_text("exit 0\n")
    with pytest.raises(AssertionError, match="printed nothing"):
        assert_script_passes(bad)
