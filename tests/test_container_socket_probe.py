#!/usr/bin/env python3
"""Tests for ops/scripts/security/container_socket_probe.py.

Hermetic part (always runs):
  * probe_socket() against REAL unix sockets in a temp dir: listening -> reachable,
    missing -> absent, and a socket in a 0700 directory owned by someone else is
    simulated with chmod 000 on the parent (skipped as root, where DAC never denies).
  * classify() with PLANTED contexts for every verdict, including a planted
    reachable escape. That proves the probe is not blind: a detector that never
    fires is indistinguishable from a clean host.
  * run_in_transient_unit() argv shape: the restricted unit really carries
    InaccessiblePaths on both sockets and NoNewPrivileges, and the escape unit
    carries none.

Live part (FLEET_SECURITY_LIVE=1; needs systemd --user and a Docker socket):
  re-demonstrates, on the host it runs on, the two claims the container-socket
  plan relies on. It does not assume them:
    1. InaccessiblePaths in a user unit makes the sockets unreachable.
    2. If the agent user is in `docker` and can reach its user manager, a
       transient unit WITHOUT the directive reaches the Docker socket and runs
       with NoNewPrivs=0. That is the escape.
  When a precondition does not hold (e.g. after the fix removes the user from
  `docker`), the test skips and states why. It never passes vacuously.

Run:  ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_container_socket_probe.py -q
      FLEET_SECURITY_LIVE=1 ...same...   (live re-demonstration)
"""
import importlib.util
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE_PATH = REPO_ROOT / "ops" / "scripts" / "security" / "container_socket_probe.py"


def _load():
    spec = importlib.util.spec_from_file_location("container_socket_probe", PROBE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


probe = _load()


# ── probe_socket against real unix sockets ───────────────────────────────────

@pytest.fixture
def sockdir():
    d = tempfile.mkdtemp(prefix="csp-")
    yield Path(d)
    os.chmod(d, 0o700)
    shutil.rmtree(d, ignore_errors=True)


def _listen(path: Path) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(path))
    s.listen(1)
    return s


def test_listening_socket_is_reachable(sockdir):
    s = _listen(sockdir / "d.sock")
    try:
        assert probe.probe_socket(str(sockdir / "d.sock"))["state"] == "reachable"
    finally:
        s.close()


def test_missing_socket_is_absent(sockdir):
    assert probe.probe_socket(str(sockdir / "nope.sock"))["state"] == "absent"


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses DAC; denial cannot be planted")
def test_unreadable_parent_is_denied(sockdir):
    inner = sockdir / "locked"
    inner.mkdir()
    s = _listen(inner / "d.sock")
    try:
        os.chmod(inner, 0o000)
        assert probe.probe_socket(str(inner / "d.sock"))["state"] == "denied"
    finally:
        os.chmod(inner, 0o700)
        s.close()


# ── classify(): every verdict, with planted contexts ─────────────────────────

ID = {"user": "agent", "uid": 1000, "groups_in_this_context": ["agent"],
      "listed_in_docker_group": True}


def ctx(docker="denied", containerd="denied", nnp="1", ran=True, rootless=False):
    c = {"ran": ran, "no_new_privs": nnp, "sockets": {
        "docker": {"state": docker, "daemon_rootless": rootless},
        "containerd": {"state": containerd}}}
    return c


def test_clean_host_exits_zero():
    rep = probe.classify(ID, ctx(), ctx(), ctx(nnp="0"))
    assert rep["violations"] == [] and rep["exit_code"] == 0
    assert rep["restricted_control_effective"] is True


def test_planted_escape_is_detected():
    # The non-blindness plant: only the escape unit reaches Docker.
    rep = probe.classify(ID, ctx(), ctx(), ctx(docker="reachable", nnp="0"))
    assert rep["violations"] == ["escape:docker"]
    assert rep["exit_code"] == 1
    assert rep["escape_drops_no_new_privs"] is True
    assert rep["daemon_rootful"] is True


def test_planted_direct_access_is_detected():
    rep = probe.classify(ID, ctx(docker="reachable"), ctx(), ctx())
    assert "direct:docker" in rep["violations"] and rep["exit_code"] == 1


def test_containerd_counts_too():
    rep = probe.classify(ID, ctx(), ctx(), ctx(containerd="reachable"))
    assert rep["violations"] == ["escape:containerd"]


def test_restricted_unit_reaching_socket_marks_control_ineffective():
    rep = probe.classify(ID, ctx(), ctx(docker="reachable"), ctx())
    assert rep["restricted_control_effective"] is False
    # The restricted unit is the experiment, not an agent context: not a violation.
    assert rep["violations"] == []


NOT_RUN = {"ran": False, "error": "Failed to connect to bus"}
ID_NOT_IN_GROUP = dict(ID, listed_in_docker_group=False)


def test_unrun_units_while_in_docker_group_is_indeterminate_not_clean():
    # Fail closed: the escape could not be measured and it could matter.
    rep = probe.classify(ID, ctx(), NOT_RUN, NOT_RUN)
    assert rep["user_manager_reachable"] is False
    assert rep["restricted_control_effective"] is None
    assert rep["exit_code"] == 2
    assert any("escape unit did not run" in r for r in rep["indeterminate"])


def test_unrun_escape_alone_is_indeterminate():
    rep = probe.classify(ID, ctx(), ctx(), NOT_RUN)
    assert rep["exit_code"] == 2


def test_unrun_restricted_alone_is_indeterminate():
    rep = probe.classify(ID, ctx(), NOT_RUN, ctx())
    assert rep["exit_code"] == 2
    assert any("restricted unit did not run" in r for r in rep["indeterminate"])


def test_unrun_units_without_any_exposure_is_clean():
    rep = probe.classify(ID_NOT_IN_GROUP, ctx(), NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 0 and rep["indeterminate"] == []


def test_world_accessible_socket_counts_as_exposure():
    direct = ctx()
    direct["sockets"]["docker"]["mode"] = "0o666"
    rep = probe.classify(ID_NOT_IN_GROUP, direct, NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 2


def test_socket_error_state_is_indeterminate():
    rep = probe.classify(ID, ctx(), ctx(), ctx(docker="error"))
    assert rep["exit_code"] == 2
    assert any("escape:docker state=error" in r for r in rep["indeterminate"])


def test_violation_wins_over_indeterminate():
    rep = probe.classify(ID, ctx(docker="reachable"), NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 1


def test_main_exit_code_follows_report(monkeypatch):
    for code in (0, 1, 2):
        monkeypatch.setattr(probe, "run_probe", lambda c=code: {
            "exit_code": c, "identity": {"user": "a", "listed_in_docker_group": False},
            "daemon_rootful": None, "contexts": {}, "restricted_control_effective": None,
            "user_manager_reachable": False, "escape_drops_no_new_privs": False,
            "violations": [], "indeterminate": []})
        assert probe.main(["--json"]) == code


def test_rootless_daemon_reported():
    rep = probe.classify(ID, ctx(docker="reachable", rootless=True), ctx(), ctx())
    assert rep["daemon_rootful"] is False


def test_empty_direct_context_is_probe_error():
    rep = probe.classify(ID, {"no_new_privs": "1", "sockets": {}}, ctx(), ctx())
    assert rep["exit_code"] == 2


# ── the transient units are built as claimed ─────────────────────────────────

def test_restricted_and_escape_unit_argv():
    calls = []

    def fake(argv, timeout):
        calls.append(argv)
        return 0, '{"no_new_privs": "0", "sockets": {}}', ""

    probe.run_in_transient_unit(fake, probe.RESTRICT_PROPS)
    probe.run_in_transient_unit(fake, [])
    restricted, escape = calls
    assert restricted[:2] == ["systemd-run", "--user"]
    props = [restricted[i + 1] for i, a in enumerate(restricted) if a == "-p"]
    assert f"InaccessiblePaths=-{probe.DOCKER_SOCK}" in props
    assert f"InaccessiblePaths=-{probe.CONTAINERD_SOCK}" in props
    assert "NoNewPrivileges=yes" in props
    assert "-p" not in escape
    assert escape[-1] == "--inner" and escape[-2] == str(PROBE_PATH)


def test_failed_systemd_run_is_reported():
    rep = probe.run_in_transient_unit(lambda a, t: (1, "", "Failed to connect to bus"), [])
    assert rep["ran"] is False and "bus" in rep["error"]


# ── live re-demonstration (opt-in) ───────────────────────────────────────────

LIVE = os.environ.get("FLEET_SECURITY_LIVE") == "1"


@pytest.mark.skipif(not LIVE, reason="set FLEET_SECURITY_LIVE=1 to re-demonstrate on this host")
def test_live_claims_reproduce():
    if not os.path.exists(probe.DOCKER_SOCK):
        pytest.skip("no Docker socket on this host")
    rep = probe.run_probe()
    if not rep["user_manager_reachable"]:
        pytest.skip("user systemd manager not reachable from this context: "
                    + str(rep["contexts"]["escape"].get("error")))
    # Claim 1: the proposed unit control works here.
    assert rep["restricted_control_effective"] is True, rep["contexts"]["restricted"]
    if not rep["identity"]["listed_in_docker_group"]:
        pytest.skip("agent user not in `docker` (the fix is in place); escape precondition gone")
    # Claim 2: a fresh unit escapes the restriction AND NoNewPrivileges.
    assert "escape:docker" in rep["violations"], rep["contexts"]["escape"]
    assert rep["contexts"]["escape"]["no_new_privs"] == "0"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
