"""Tests for fleet_doctor/container_socket.py (plan B3 doctor checks)."""
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "container_socket", REPO_ROOT / "ops" / "scripts" / "manage" / "fleet_doctor" / "container_socket.py")
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)


class Res:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail="", fix=""):
        self.checks.append((name, status, detail, fix))


@pytest.fixture(autouse=True)
def _linux_host(monkeypatch):
    monkeypatch.setattr(cs, "_is_linux", lambda: True)


def test_non_linux_host_is_info_not_a_permanent_fail(monkeypatch, probe):
    monkeypatch.setattr(cs, "_is_linux", lambda: False)
    res = Res()
    cs.check_container_socket(res, runner=lambda a, t: pytest.fail("must not run"), probe=probe)
    assert [(c[0], c[1]) for c in res.checks] == [(cs.SOCKET_CHECK, "INFO")]


def test_linux_host_still_fails_closed_without_probe(tmp_path):
    res = Res()
    cs.check_container_socket(res, probe=tmp_path / "missing.py")
    assert res.checks[0][1] == "FAIL"


@pytest.fixture
def probe(tmp_path):
    p = tmp_path / "probe.py"
    p.write_text("# stand-in\n")
    return p


def _report(code, violations=(), indeterminate=()):
    return json.dumps({"exit_code": code, "violations": list(violations),
                       "indeterminate": list(indeterminate)})


def _run_socket(probe, rc, out, err=""):
    res = Res()
    calls = []

    def runner(argv, timeout):
        calls.append((argv, timeout))
        return rc, out, err
    cs.check_container_socket(res, runner=runner, probe=probe)
    assert len(res.checks) == 1 and res.checks[0][0] == cs.SOCKET_CHECK
    return res.checks[0], calls


def test_clean_probe_is_pass(probe):
    (name, status, detail, _), calls = _run_socket(probe, 0, _report(0))
    assert status == "PASS"
    argv, timeout = calls[0]
    assert argv[-2:] == [str(probe), "--json"] and "-I" in argv and timeout == cs.PROBE_TIMEOUT


def test_violation_is_fail_and_names_it(probe):
    (_, status, detail, fix), _ = _run_socket(
        probe, 1, _report(1, ["direct:docker", "escape:docker"]))
    assert status == "FAIL" and "direct:docker" in detail and "escape:docker" in detail
    assert "B4" in fix


def test_indeterminate_is_fail_never_pass(probe):
    (_, status, detail, _), _ = _run_socket(
        probe, 2, _report(2, indeterminate=["escape unit did not run: timeout"]))
    assert status == "FAIL" and "cannot determine" in detail and "timeout" in detail


def test_missing_probe_is_fail(tmp_path):
    res = Res()
    cs.check_container_socket(res, runner=lambda *a: pytest.fail("must not run"),
                              probe=tmp_path / "absent.py")
    assert res.checks[0][1] == "FAIL" and "not deployed" in res.checks[0][2]


@pytest.mark.parametrize("rc,out,why", [
    (None, "", "did not complete"),                  # timeout / exec failure
    (1, "not json", "unparseable"),
    (0, "[]", "unparseable"),                        # JSON but not an object
    (0, _report(1, ["direct:docker"]), "disagrees"),   # rc says clean, report says not
    (1, _report(0), "disagrees"),
    (3, _report(3), "disagrees"),                    # unknown exit code
    (0, json.dumps({"violations": []}), "disagrees"),   # no exit_code in report
], ids=["timeout", "not-json", "not-object", "rc0-report1", "rc1-report0", "unknown-code",
        "no-exit-code"])
def test_any_anomaly_is_fail_never_pass(probe, rc, out, why):
    (_, status, detail, _), _ = _run_socket(probe, rc, out, err="timed out after 180s")
    assert status == "FAIL" and why in detail


@pytest.mark.parametrize("rc,report,why", [
    (0, {"exit_code": 0, "violations": ["direct:docker"], "indeterminate": []}, "inconsistent"),
    (0, {"exit_code": 0, "violations": [], "indeterminate": ["escape unit did not run"]}, "inconsistent"),
    (1, {"exit_code": 1, "violations": [], "indeterminate": []}, "inconsistent"),
    (2, {"exit_code": 2, "violations": [], "indeterminate": []}, "inconsistent"),
    (2, {"exit_code": 2, "violations": ["direct:docker"], "indeterminate": ["x"]}, "inconsistent"),
    (0, {"exit_code": 0}, "lacks valid"),
    (0, {"exit_code": 0, "violations": [], "indeterminate": None}, "lacks valid"),
    (0, {"exit_code": 0, "violations": "none", "indeterminate": []}, "lacks valid"),
    (0, {"exit_code": 0, "violations": [], "indeterminate": [{"x": 1}]}, "lacks valid"),
    (1, {"exit_code": 1, "violations": [7], "indeterminate": []}, "lacks valid"),
], ids=["0-with-violation", "0-with-undetermined", "1-without-violation",
        "2-without-undetermined", "2-with-violation", "0-missing-lists",
        "0-null-list", "0-string-not-list", "0-non-string-item", "1-non-string-item"])
def test_internally_consistent_code_but_malformed_fields_fail(probe, rc, report, why):
    (_, status, detail, _), _ = _run_socket(probe, rc, json.dumps(report))
    assert status == "FAIL" and why in detail


def test_real_probe_report_shape_is_accepted(probe):
    """A report shaped exactly like the real probe's (extra keys allowed)."""
    rep = {"identity": {}, "contexts": {}, "daemon_rootful": True,
           "restricted_control_effective": True, "user_manager_reachable": True,
           "escape_drops_no_new_privs": True, "violations": [], "indeterminate": [],
           "exit_code": 0}
    (_, status, _, _), _ = _run_socket(probe, 0, json.dumps(rep))
    assert status == "PASS"


def _run_ratchet(tmp_path, rc, out, err=""):
    tool = tmp_path / "docker_callers.py"
    tool.write_text("# stand-in\n")
    res = Res()
    cs.check_docker_caller_ratchet(res, runner=lambda argv, t: (rc, out, err), ratchet=tool)
    assert len(res.checks) == 1 and res.checks[0][0] == cs.RATCHET_CHECK
    return res.checks[0]


def test_ratchet_ok_is_pass(tmp_path):
    assert _run_ratchet(tmp_path, 0, "OK: 72 allowlisted docker callers, none new\n")[1] == "PASS"


def test_ratchet_new_caller_is_fail_and_named(tmp_path):
    out = ("NEW docker caller (not allowlisted): plugins/x.py [exec; agent-runtime]\n"
           "FAIL: agent code must not shell to docker\n")
    _, status, detail, fix = _run_ratchet(tmp_path, 1, out)
    assert status == "FAIL" and "plugins/x.py" in detail and "never add" in fix


@pytest.mark.parametrize("rc", [2, None, 7])
def test_ratchet_unmeasurable_is_fail(tmp_path, rc):
    _, status, detail, _ = _run_ratchet(tmp_path, rc, "", "ERROR: inventory incomplete: x")
    assert status == "FAIL" and "could not be measured" in detail


def test_ratchet_missing_tool_is_fail(tmp_path):
    res = Res()
    cs.check_docker_caller_ratchet(res, runner=lambda *a: pytest.fail("must not run"),
                                   ratchet=tmp_path / "absent.py")
    assert res.checks[0][1] == "FAIL"


def test_real_runner_timeout_maps_to_none():
    import sys
    rc, out, err = cs._run([sys.executable, "-c", "import time; time.sleep(5)"], 1)
    assert rc is None and "timed out" in err


def test_real_ratchet_on_this_repo_passes():
    """End to end with the real tool on this checkout."""
    res = Res()
    cs.check_docker_caller_ratchet(res, ratchet=REPO_ROOT / "ops" / "scripts" / "security" / "docker_callers.py")
    assert res.checks[0][1] == "PASS", res.checks


def test_checks_are_wired_into_the_doctor():
    cli = (REPO_ROOT / "ops" / "scripts" / "manage" / "fleet_doctor" / "cli.py").read_text()
    assert "from .container_socket import check_container_socket, check_docker_caller_ratchet" in cli
    full = cli[cli.index("all_checks = ["):cli.index("if do_quick:")]
    assert "check_container_socket," in full and "check_docker_caller_ratchet," in full


def test_probe_and_module_are_in_the_deploy_map():
    fu = (REPO_ROOT / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert ('register "ops/scripts/security/container_socket_probe.py" '
            '"${FLEET_DEPLOY_HOME}/scripts/security/container_socket_probe.py"') in fu
    assert ('register "ops/scripts/manage/fleet_doctor/container_socket.py" '
            '"${FLEET_DEPLOY_HOME}/scripts/fleet_doctor/container_socket.py"') in fu
    assert str(cs.PROBE).endswith("scripts/security/container_socket_probe.py")
