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
import errno
import importlib.util
import json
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
    s.listen(8)  # a backlog of 1 can refuse the probe's second connect (flaky on macOS)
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


def ctx(docker="denied", containerd="denied", nnp="1", ran=True, rootless=False,
        mode="0o660"):
    # A realistic report: the probe records the mode whenever stat() succeeds.
    c = {"ran": ran, "no_new_privs": nnp, "sockets": {
        "docker": {"state": docker, "daemon_rootless": rootless, "mode": mode},
        "containerd": {"state": containerd, "mode": mode}}}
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


def test_unrun_restricted_control_without_any_exposure_is_clean():
    """The restricted unit is only the control experiment: with no exposure
    and the escape context MEASURED clean, its absence cannot change the answer."""
    rep = probe.classify(ID_NOT_IN_GROUP, ctx(), NOT_RUN, ctx(nnp="0"))
    assert rep["exit_code"] == 0 and rep["indeterminate"] == []


def test_unrun_escape_is_indeterminate_even_without_exposure():
    """r26: the escape unit measures the real boundary. Access the exposure
    heuristic cannot see (a POSIX ACL, a socket hidden from the agent's own
    unit) shows only there, so an unmeasured escape is never read as clean."""
    for restricted in (NOT_RUN, ctx()):
        rep = probe.classify(ID_NOT_IN_GROUP, ctx(), restricted, NOT_RUN)
        assert rep["exit_code"] == 2, rep
        assert any(i.startswith("escape unit did not run") for i in rep["indeterminate"])


def test_world_accessible_socket_counts_as_exposure():
    direct = ctx()
    direct["sockets"]["docker"]["mode"] = "0o666"
    rep = probe.classify(ID_NOT_IN_GROUP, direct, NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 2


def test_socket_error_state_is_indeterminate():
    rep = probe.classify(ID, ctx(), ctx(), ctx(docker="error"))
    assert rep["exit_code"] == 2
    assert any(r.startswith("escape:docker state='error'") for r in rep["indeterminate"])


def test_violation_wins_over_indeterminate():
    rep = probe.classify(ID, ctx(docker="reachable"), NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 1


# ── partial / malformed reports never read as clean ─────────────────────────

def _without(c, sock):
    c = json.loads(json.dumps(c))
    del c["sockets"][sock]
    return c


@pytest.mark.parametrize("sock", ["docker", "containerd"])
def test_direct_missing_socket_entry_is_indeterminate(sock):
    rep = probe.classify(ID_NOT_IN_GROUP, _without(ctx(), sock), ctx(), ctx())
    assert rep["exit_code"] == 2
    assert f"direct:{sock} missing" in rep["indeterminate"]


@pytest.mark.parametrize("state", [None, "", "weird", "REACHABLE"])
def test_direct_unknown_state_is_indeterminate(state):
    d = ctx()
    d["sockets"]["docker"]["state"] = state
    rep = probe.classify(ID_NOT_IN_GROUP, d, ctx(), ctx())
    assert rep["exit_code"] == 2


def test_direct_non_dict_entry_is_indeterminate():
    d = ctx()
    d["sockets"]["docker"] = "reachable"
    assert probe.classify(ID, d, ctx(), ctx())["exit_code"] == 2


def test_escape_partial_report_is_indeterminate():
    rep = probe.classify(ID, ctx(), ctx(), _without(ctx(nnp="0"), "docker"))
    assert rep["exit_code"] == 2 and "escape:docker missing" in rep["indeterminate"]


def test_restricted_partial_report_is_not_called_effective():
    rep = probe.classify(ID, ctx(), _without(ctx(), "docker"), ctx())
    assert rep["restricted_control_effective"] is None
    assert rep["exit_code"] == 2


def test_complete_denied_reports_are_clean():
    # Control for the cases above: a full report with known states is clean.
    assert probe.classify(ID, ctx(), ctx(), ctx(docker="absent"))["exit_code"] == 0


# ── docker-group membership: every route, not just gr_mem ────────────────────

from collections import namedtuple  # noqa: E402

PW = namedtuple("PW", "pw_name pw_gid")
GR = namedtuple("GR", "gr_name gr_gid gr_mem")
DOCKER_GID = 986


def _membership(pw, gr_mem=(), grouplist=(), procgroups=(), group_exists=True,
                grouplist_raises=False, pw_missing=False):
    def getpwuid(uid):
        if pw_missing:
            raise KeyError(uid)
        return pw

    def getgrnam(name):
        if not group_exists:
            raise KeyError(name)
        return GR("docker", DOCKER_GID, list(gr_mem))

    def getgrouplist(name, gid):
        if grouplist_raises:
            raise OSError("nss")
        return list(grouplist)

    return probe.docker_group_membership(
        1000, getpwuid=getpwuid, getgrnam=getgrnam,
        getgrouplist=getgrouplist, getgroups=lambda: list(procgroups))


def test_primary_group_docker_counts_even_if_absent_from_gr_mem():
    member, via = _membership(PW("agent", DOCKER_GID), gr_mem=[])
    assert member and "primary group" in via


def test_supplementary_via_nss_counts_even_if_absent_from_gr_mem():
    # e.g. membership from a directory service: gr_mem empty, NSS list has it
    member, via = _membership(PW("agent", 1000), gr_mem=[], grouplist=[1000, DOCKER_GID])
    assert member and via == ["getgrouplist"]


def test_live_process_group_counts():
    member, via = _membership(PW("agent", 1000), procgroups=[DOCKER_GID])
    assert member and via == ["process groups"]


def test_gr_mem_counts():
    member, via = _membership(PW("agent", 1000), gr_mem=["agent"], grouplist=[1000])
    assert member and "gr_mem" in via


def test_not_a_member_by_any_route():
    assert _membership(PW("agent", 1000), gr_mem=["other"], grouplist=[1000],
                       procgroups=[1000, 65534]) == (False, [])


def test_no_docker_group_is_not_member():
    member, _ = _membership(PW("agent", 1000), group_exists=False)
    assert member is False


def test_lookup_failures_fail_closed():
    assert _membership(PW("agent", 1000), grouplist_raises=True)[0] is True
    assert _membership(PW("agent", 1000), pw_missing=True)[0] is True


@pytest.mark.parametrize("step", ["getgrnam", "getpwuid", "getgrouplist", "getgroups"])
@pytest.mark.parametrize("exc", [OSError("nss down"), RuntimeError("boom"), PermissionError()])
def test_any_lookup_exception_fails_closed(step, exc):
    def boom(*a, **k):
        raise exc
    fns = dict(getpwuid=lambda uid: PW("agent", 1000),
               getgrnam=lambda n: GR("docker", DOCKER_GID, []),
               getgrouplist=lambda n, g: [1000], getgroups=lambda: [1000])
    fns[step] = boom
    member, via = probe.docker_group_membership(1000, **fns)
    assert member is True
    assert any(v.startswith(f"{step} failed") for v in via)


def test_missing_group_keyerror_is_the_only_not_member_failure():
    def no_group(n):
        raise KeyError(n)
    member, via = probe.docker_group_membership(
        1000, getgrnam=no_group, getpwuid=lambda u: PW("agent", 1000),
        getgrouplist=lambda n, g: [1000], getgroups=lambda: [1000])
    assert member is False and via == ["no docker group on this host"]


# ── Docker HTTP exchange against a mock daemon on a real unix socket ──────────

import threading  # noqa: E402


class MockDaemon:
    """Unix-socket HTTP server that records every request line it receives."""

    def __init__(self, path, responses):
        self.path, self.responses, self.requests = str(path), responses, []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(8)
        self.stop = False
        self.t = threading.Thread(target=self._serve, daemon=True)
        self.t.start()

    def _serve(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                data = b""
                c.settimeout(2)
                try:
                    while b"\r\n\r\n" not in data:
                        b = c.recv(4096)
                        if not b:
                            break
                        data += b
                except OSError:
                    pass
                if not data:          # bare connect() from the reachability check
                    continue
                line = data.split(b"\r\n", 1)[0].decode()
                self.requests.append(line)
                path = line.split(" ")[1] if " " in line else ""
                try:
                    c.sendall(self.responses.get(path, b"HTTP/1.0 404 Not Found\r\n\r\n"))
                except OSError:
                    pass        # the probe gave up (deadline) and closed first

    def close(self):
        self.stop = True
        self.sock.close()


def _ok(body: str) -> bytes:
    return f"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n{body}".encode()


INFO = json.dumps({"DockerRootDir": "/var/lib/docker", "ServerVersion": "29.0",
                   "SecurityOptions": ["name=seccomp,profile=builtin"]})


@pytest.fixture
def daemon(sockdir):
    made = []

    def make(responses):
        d = MockDaemon(sockdir / "docker.sock", responses)
        made.append(d)
        return d
    yield make
    for d in made:
        d.close()


def _assert_read_only(d):
    assert d.requests, "probe sent no HTTP request at all"
    for line in d.requests:
        method, path = line.split(" ")[:2]
        assert method == "GET", f"mutating request sent: {line}"
        assert path in ("/_ping", "/info"), f"unexpected endpoint: {line}"


def test_docker_exchange_is_ping_then_info_and_read_only(daemon):
    d = daemon({"/_ping": _ok("OK"), "/info": _ok(INFO)})
    r = probe.probe_socket(d.path, http_ping=True)
    assert r["state"] == "reachable" and r["ping_status"] == 200
    assert r["daemon_rootless"] is False and r["daemon_root_dir"] == "/var/lib/docker"
    assert [l.split(" ")[1] for l in d.requests] == ["/_ping", "/info"]
    _assert_read_only(d)


def test_rootless_daemon_detected_from_info(daemon):
    info = json.dumps({"SecurityOptions": ["name=rootless", "name=seccomp"]})
    d = daemon({"/_ping": _ok("OK"), "/info": _ok(info)})
    assert probe.probe_socket(d.path, http_ping=True)["daemon_rootless"] is True
    _assert_read_only(d)


@pytest.mark.parametrize("reply", [
    b"HTTP/1.0 500 Internal Server Error\r\n\r\n",   # non-200
    b"garbage-not-http",                              # malformed
    b"",                                              # closes without a reply
])
def test_non_200_or_malformed_ping_is_still_reachable_fail_closed(daemon, reply):
    d = daemon({"/_ping": reply})
    r = probe.probe_socket(d.path, http_ping=True)
    assert r["state"] == "reachable"           # connect() succeeded: access exists
    assert r["daemon_rootless"] is None        # daemon facts unknown, not guessed
    assert all("/info" not in l for l in d.requests)  # nothing more after a bad ping
    _assert_read_only(d)
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx())
    assert rep["exit_code"] == 1 and rep["daemon_rootful"] is None


def test_malformed_info_json_keeps_reachable_and_records_error(daemon):
    d = daemon({"/_ping": _ok("OK"), "/info": _ok("{not json")})
    r = probe.probe_socket(d.path, http_ping=True)
    assert r["state"] == "reachable" and r["http_error"] == "JSONDecodeError"
    assert r["daemon_rootless"] is None
    _assert_read_only(d)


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



@pytest.mark.parametrize("line", ["POST /containers/create HTTP/1.0",
                                  "GET /containers/json HTTP/1.0",
                                  "DELETE /images/x HTTP/1.0"])
def test_read_only_assertion_is_not_blind(line):
    class Fake:
        requests = [line]
    with pytest.raises(AssertionError):
        _assert_read_only(Fake())


# ── conflicting lookups: any positive route wins ─────────────────────────────

@pytest.mark.parametrize("pw_gid,gr_mem,expect_via", [
    (DOCKER_GID, [], "primary group"),     # primary gid says member
    (1000, ["agent"], "gr_mem"),           # gr_mem says member
])
def test_membership_holds_when_getgrouplist_omits_docker(pw_gid, gr_mem, expect_via):
    # getgrouplist SUCCEEDS but leaves the docker gid out (e.g. a stale NSS cache).
    member, via = _membership(PW("agent", pw_gid), gr_mem=gr_mem, grouplist=[1000])
    assert member is True and expect_via in via and "getgrouplist" not in via


# ── restricted-context gaps: blocking only when they could matter ────────────

@pytest.mark.parametrize("state", ["error", "weird", None])
def test_restricted_gap_without_exposure_does_not_block(state):
    r = ctx()
    r["sockets"]["docker"]["state"] = state
    rep = probe.classify(ID_NOT_IN_GROUP, ctx(), r, ctx())
    assert rep["exit_code"] == 0
    assert rep["restricted_control_effective"] is None   # never claimed effective


@pytest.mark.parametrize("state", ["error", "weird", None])
def test_restricted_gap_with_exposure_is_indeterminate(state):
    r = ctx()
    r["sockets"]["docker"]["state"] = state
    rep = probe.classify(ID, ctx(), r, ctx())
    assert rep["exit_code"] == 2
    assert any(x.startswith("restricted:docker state=") for x in rep["indeterminate"])


# ── malformed `sockets` containers never read as clean ───────────────────────

BAD_CONTAINERS = [None, {}, [], "reachable", 0, ["docker"]]


@pytest.mark.parametrize("bad", BAD_CONTAINERS, ids=repr)
@pytest.mark.parametrize("ident", [ID, ID_NOT_IN_GROUP], ids=["exposed", "not-exposed"])
def test_direct_malformed_sockets_container_is_indeterminate(bad, ident):
    direct = {"no_new_privs": "1", "sockets": bad}
    rep = probe.classify(ident, direct, ctx(), ctx())
    assert rep["exit_code"] == 2 and "direct:no socket report" in rep["indeterminate"]


@pytest.mark.parametrize("bad", BAD_CONTAINERS + ["<missing>"], ids=repr)
@pytest.mark.parametrize("ident", [ID, ID_NOT_IN_GROUP], ids=["exposed", "not-exposed"])
def test_escape_ran_but_malformed_sockets_is_indeterminate(bad, ident):
    esc = {"ran": True, "no_new_privs": "0"}
    if bad != "<missing>":
        esc["sockets"] = bad
    rep = probe.classify(ident, ctx(), ctx(), esc)
    assert rep["exit_code"] == 2 and "escape:no socket report" in rep["indeterminate"]


# ── malformed mode / identity: fail closed, never crash ──────────────────────

@pytest.mark.parametrize("mode", ["rw-rw----", "0o9", "", None, 660.0, [], "<missing>"],
                         ids=repr)
def test_malformed_mode_counts_as_exposure_and_never_crashes(mode):
    d = ctx()
    for s in d["sockets"].values():
        if mode == "<missing>":
            s.pop("mode")
        else:
            s["mode"] = mode
    rep = probe.classify(ID_NOT_IN_GROUP, d, NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 2      # unmeasured escape + exposure unknown


def test_absent_socket_without_mode_is_not_exposure():
    d = ctx(docker="absent", containerd="absent")
    for s in d["sockets"].values():
        s.pop("mode")
    esc = ctx(docker="absent", containerd="absent", nnp="0")
    assert probe.classify(ID_NOT_IN_GROUP, d, NOT_RUN, esc)["exit_code"] == 0


@pytest.mark.parametrize("ident", [{}, {"user": "a"}, {"listed_in_docker_group": None},
                                   {"listed_in_docker_group": "no"}, None, "agent"],
                         ids=repr)
def test_malformed_identity_counts_as_exposure(ident):
    rep = probe.classify(ident, ctx(), NOT_RUN, NOT_RUN)
    assert rep["exit_code"] == 2


# ── HTTP exchange failures after a successful connect() ──────────────────────

class _Silent(dict):
    """Responses mapping whose replies never arrive in time."""
    def get(self, path, default=None):
        import time
        time.sleep(2)
        return b""


def test_http_timeout_after_connect_is_still_reachable(daemon, monkeypatch):
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.3)
    d = daemon({})
    d.responses = _Silent()               # accept the request, never answer in time
    r = probe.probe_socket(d.path, http_ping=True)
    assert r["state"] == "reachable"
    assert r["http_error"] in ("TimeoutError", "timeout")
    assert r["daemon_rootless"] is None


@pytest.mark.parametrize("exc", [ConnectionResetError(), BrokenPipeError(), OSError("x")],
                         ids=lambda e: e.__class__.__name__)
def test_http_oserror_after_connect_is_still_reachable(sockdir, monkeypatch, exc):
    s = _listen(sockdir / "d.sock")
    try:
        def boom(*a, **k):
            raise exc
        monkeypatch.setattr(probe, "_http_over_unix", boom)
        r = probe.probe_socket(str(sockdir / "d.sock"), http_ping=True)
        assert r["state"] == "reachable"
        assert r["http_error"] == exc.__class__.__name__
        assert r["daemon_rootless"] is None
    finally:
        s.close()


def test_silent_daemon_end_to_end_completes_and_reports_violation(daemon, monkeypatch):
    """A daemon that accepts but never answers must not hang the probe or abort
    it: the full inner report completes in bounded time, and the verdict is
    exit 1 (reachable means access exists), with daemon facts unknown."""
    import time
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.3)
    d = daemon({})
    d.responses = _Silent()
    monkeypatch.setattr(probe, "DOCKER_SOCK", d.path)
    monkeypatch.setattr(probe, "CONTAINERD_SOCK", d.path + ".absent")
    t0 = time.monotonic()
    inner = probe.inner_report()
    elapsed = time.monotonic() - t0
    assert elapsed < 5, f"probe stalled {elapsed:.1f}s on a silent daemon"
    assert inner["sockets"]["docker"]["state"] == "reachable"
    assert inner["sockets"]["containerd"]["state"] == "absent"
    rep = probe.classify(ID_NOT_IN_GROUP, inner, ctx(), ctx())
    assert rep["exit_code"] == 1 and rep["violations"] == ["direct:docker"]
    assert rep["daemon_rootful"] is None
    assert set(rep) >= {"identity", "contexts", "violations", "indeterminate",
                        "exit_code", "daemon_rootful"}


def test_connect_check_uses_the_same_configurable_timeout(sockdir, monkeypatch):
    """The reachability connect() is bounded by the configurable HTTP_TIMEOUT
    budget (the remaining time of the one shared deadline), never a separate
    hard-coded value. The timed proof that the whole call stays within one
    budget is test_reachability_and_http_share_one_deadline."""
    seen = []
    real = socket.socket

    class Spy(real):
        def settimeout(self, v):
            seen.append(v)
            return super().settimeout(v)
    monkeypatch.setattr(probe.socket, "socket", Spy)
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.25)
    s = _listen(sockdir / "d.sock")
    try:
        assert probe.probe_socket(str(sockdir / "d.sock"))["state"] == "reachable"
    finally:
        s.close()
    assert seen and all(0.2 < v <= 0.25 for v in seen), seen


# ── evidence generator: live outcome from structured report; refuses on failure ─

CAPTURE_PATH = REPO_ROOT / "ops" / "scripts" / "security" / "capture_container_socket_evidence.py"


def _load_capture():
    spec = importlib.util.spec_from_file_location("capture_cse", CAPTURE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


capture = _load_capture()
live_test_name = "test_live_claims_reproduce"


def _junit(body: str, name: str = live_test_name) -> str:
    return (f'<testsuites><testsuite name="pytest"><testcase classname="tests.x" '
            f'name="{name}" time="0.1">{body}</testcase></testsuite></testsuites>')


@pytest.mark.parametrize("xml,expected", [
    (_junit(""), "PASSED"),
    (_junit('<failure message="assert PASSED == x">PASSED tests/x::' + live_test_name + '</failure>'),
     "FAILED"),                                       # misleading PASSED inside a failure
    (_junit('<error message="PASSED">setup PASSED</error>'), "ERROR"),
    (_junit('<skipped message="set FLEET_SECURITY_LIVE=1 ... PASSED"/>'), "SKIPPED"),
    (_junit("", name="test_something_else"), "ERROR"),   # our test absent
    (_junit("") .replace("</testsuite>", '<testcase name="' + live_test_name + '"/></testsuite>'),
     "ERROR"),                                         # ambiguous: two matches
    ("PASSED tests/test_container_socket_probe.py::" + live_test_name, "ERROR"),  # console text, not XML
    ("", "ERROR"),
])
def test_live_outcome_comes_only_from_structured_report(xml, expected):
    assert capture.outcome_from_junit(xml) == expected


class _FakeProbe:
    @staticmethod
    def run_probe():
        return {"identity": {"user": "u", "listed_in_docker_group": True},
                "daemon_rootful": True, "contexts": {"direct": {"no_new_privs": "1"}},
                "restricted_control_effective": True, "user_manager_reachable": True,
                "escape_drops_no_new_privs": True, "violations": ["escape:docker"],
                "indeterminate": [], "exit_code": 1}


@pytest.mark.parametrize("outcome", ["FAILED", "ERROR", "SKIPPED"])
def test_generator_refuses_to_write_unless_live_test_passed(tmp_path, monkeypatch, outcome):
    out = tmp_path / "evidence.md"
    out.write_text("PREVIOUS RECORD")
    monkeypatch.setattr(capture, "_load_probe", lambda: _FakeProbe)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", outcome, "console"))
    assert capture.main([str(out)]) == 4
    assert out.read_text() == "PREVIOUS RECORD"          # untouched, not overwritten


def test_generator_writes_when_live_test_passed(tmp_path, monkeypatch):
    out = tmp_path / "evidence.md"
    monkeypatch.setattr(capture, "_load_probe", lambda: _FakeProbe)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", "PASSED", "console"))
    assert capture.main([str(out)]) == 0
    text = out.read_text()
    assert "| Live re-demonstration test (`test_live_claims_reproduce`) | PASSED |" in text
    assert "Redacted copy, not verbatim" in text


@pytest.mark.parametrize("override,why", [
    ({"restricted_control_effective": False}, "restricted_control_effective"),
    ({"restricted_control_effective": None}, "restricted_control_effective"),
    ({"violations": ["direct:docker"]}, "escape:docker"),
    ({"violations": []}, "escape:docker"),
    ({"escape_drops_no_new_privs": False}, "escape_drops_no_new_privs"),
    ({"user_manager_reachable": False}, "user manager"),
])
def test_generator_rejects_passed_live_test_when_probe_lacks_claims(tmp_path, monkeypatch,
                                                                    override, why):
    out = tmp_path / "evidence.md"
    rep = _FakeProbe.run_probe()
    rep.update(override)

    class P:
        @staticmethod
        def run_probe():
            return rep
    monkeypatch.setattr(capture, "_load_probe", lambda: P)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", "PASSED", "console"))
    assert capture.main([str(out)]) == 5
    assert not out.exists()
    ok, reasons = capture.claims_demonstrated(rep)
    assert not ok and any(why in r for r in reasons)


def test_full_run_probe_bounded_on_silent_docker_daemon(daemon, monkeypatch):
    """End to end through run_probe(): every context (direct, restricted, escape)
    runs the REAL inner probe against the Docker socket path in use, here a
    silent Docker-compatible daemon that accepts and never answers. The runner
    stands in for systemd-run only by executing the inner probe in-process. The
    restricted unit's InaccessiblePaths is honoured by reporting the socket
    denied. The complete run must finish in bounded time, classify the socket
    reachable, exit 1, and leave daemon facts unknown."""
    import time
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.3)
    d = daemon({})
    d.responses = _Silent()
    monkeypatch.setattr(probe, "DOCKER_SOCK", d.path)
    monkeypatch.setattr(probe, "CONTAINERD_SOCK", d.path + ".absent")
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        rep = probe.inner_report()
        if any(a.startswith("InaccessiblePaths=") for a in argv):
            for s in rep["sockets"].values():
                s.update(state="denied")
        rep["no_new_privs"] = "1" if "NoNewPrivileges=yes" in argv else "0"
        return 0, json.dumps(rep), ""

    monkeypatch.setattr(probe, "identity_facts", lambda: dict(ID))
    t0 = time.monotonic()
    rep = probe.run_probe(runner)
    elapsed = time.monotonic() - t0
    assert elapsed < 10, f"full probe stalled {elapsed:.1f}s"
    assert len(calls) == 2 and calls[0][:2] == ["systemd-run", "--user"]
    assert rep["contexts"]["direct"]["sockets"]["docker"]["state"] == "reachable"
    assert rep["contexts"]["escape"]["sockets"]["docker"]["state"] == "reachable"
    assert rep["violations"] == ["direct:docker", "escape:docker"]
    assert rep["restricted_control_effective"] is True
    assert rep["exit_code"] == 1 and rep["daemon_rootful"] is None


# ── precedence: a proven violation wins over an incomplete report ────────────

@pytest.mark.parametrize("gap", ["containerd-missing", "containerd-error",
                                 "containerd-unknown", "containerd-non-dict"])
@pytest.mark.parametrize("where", ["direct", "escape"])
def test_incomplete_report_with_reachable_socket_still_exits_1(gap, where):
    c = ctx(docker="reachable", nnp="0" if where == "escape" else "1")
    if gap == "containerd-missing":
        del c["sockets"]["containerd"]
    elif gap == "containerd-error":
        c["sockets"]["containerd"]["state"] = "error"
    elif gap == "containerd-unknown":
        c["sockets"]["containerd"]["state"] = "weird"
    else:
        c["sockets"]["containerd"] = "garbage"
    direct, escape = (c, ctx()) if where == "direct" else (ctx(), c)
    rep = probe.classify(ID, direct, ctx(), escape)
    assert f"{where}:docker" in rep["violations"]
    assert rep["exit_code"] == 1                       # violation wins over 2
    assert any(x.startswith(f"{where}:containerd") for x in rep["indeterminate"])


@pytest.mark.parametrize("override", [
    {"indeterminate": ["escape:containerd state='error' (EIO)"]},
    {"indeterminate": ["direct:no socket report"], "exit_code": 1},
    {"exit_code": 2},
    {"exit_code": 0},
    {"exit_code": None},
], ids=["indeterminate", "indeterminate-exit1", "exit2", "exit0", "exit-missing"])
def test_main_rejects_passed_live_test_on_incomplete_probe_report(tmp_path, monkeypatch,
                                                                  override):
    """Through main(): claims look true and the live test PASSED, but the probe
    report is incomplete. Nothing may be written (exit 5)."""
    out = tmp_path / "evidence.md"
    out.write_text("PREVIOUS RECORD")
    rep = _FakeProbe.run_probe()
    rep.update(override)

    class P:
        @staticmethod
        def run_probe():
            return rep
    monkeypatch.setattr(capture, "_load_probe", lambda: P)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", "PASSED", "console"))
    assert capture.main([str(out)]) == 5
    assert out.read_text() == "PREVIOUS RECORD"


class _HoldOpen:
    """Peer that answers with headers/body data but NEVER closes the connection.
    `drip` sends one byte every 0.1s forever (each byte would reset a per-recv
    timeout); otherwise one chunk, then silence while keeping the socket open."""
    def __init__(self, path, drip=False):
        import threading
        self.path, self.drip, self.stop = str(path), drip, False
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import time
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                c.settimeout(0.5)
                try:
                    if not c.recv(4096):
                        continue    # bare connect() from the reachability check
                except OSError:
                    continue
                c.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nO")
                while not self.stop:
                    if self.drip:
                        c.sendall(b"K")
                    time.sleep(0.1)
            except OSError:
                pass
            finally:
                c.close()

    def close(self):
        self.stop = True
        self.sock.close()


@pytest.mark.parametrize("drip", [False, True], ids=["data-then-silent-open", "drip-feed"])
def test_peer_that_never_closes_is_bounded_and_reachable(sockdir, monkeypatch, drip):
    import time
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.4)
    peer = _HoldOpen(sockdir / "d.sock", drip=drip)
    try:
        t0 = time.monotonic()
        r = probe.probe_socket(peer.path, http_ping=True)
        elapsed = time.monotonic() - t0
    finally:
        peer.close()
    assert elapsed < 2.0, f"probe held {elapsed:.2f}s by a peer that never closes"
    assert r["state"] == "reachable"
    assert r["http_error"] in ("TimeoutError", "timeout")
    assert r["daemon_rootless"] is None


def test_oversized_response_is_capped(sockdir, monkeypatch):
    monkeypatch.setattr(probe, "MAX_HTTP_BYTES", 1000)
    s = _listen(sockdir / "d.sock")
    import threading

    def serve():
        for _ in range(4):
            try:
                c, _ = s.accept()
            except OSError:
                return
            try:
                c.settimeout(0.5)
                if not c.recv(4096):      # bare connect() from the reachability check
                    continue
                c.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + b"x" * 5000)
            except OSError:
                pass
            finally:
                c.close()
    threading.Thread(target=serve, daemon=True).start()
    try:
        r = probe.probe_socket(str(sockdir / "d.sock"), http_ping=True)
    finally:
        s.close()
    assert r["state"] == "reachable" and r["http_error"] == "ValueError"


class _StallSocket:
    """Socket stand-in whose connect/sendall stall far longer than the budget,
    honouring whatever timeout was set (as a real blocking socket would)."""
    stall_on = "connect"

    def __init__(self, *a):
        self.t = None
        self.timeouts = []

    def settimeout(self, t):
        self.t = t
        self.timeouts.append(t)

    def _stall(self):
        import time
        time.sleep(min(self.t, 5))
        raise TimeoutError("timed out")

    def connect(self, path):
        if self.stall_on == "connect":
            self._stall()

    def sendall(self, data):
        if self.stall_on == "send":
            self._stall()

    def recv(self, n):
        return b""

    def close(self):
        pass


@pytest.mark.parametrize("stage", ["connect", "send"])
def test_overall_deadline_bounds_connect_and_send(stage):
    import time
    sock = type("S", (_StallSocket,), {"stall_on": stage})
    made = []

    def factory(*a):
        made.append(sock())
        return made[-1]
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        probe._http_over_unix("/nonexistent", "/_ping", timeout=0.3, _socket=factory)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8, f"{stage} stall held {elapsed:.2f}s against a 0.3s budget"
    assert all(0 < t <= 0.3 for t in made[0].timeouts), made[0].timeouts


@pytest.mark.parametrize("info", ['["a", "b"]', '"scalar"', "42", "null", "true",
                                  '{"SecurityOptions": "name=rootless"}',
                                  '{"SecurityOptions": 7}'])
def test_non_object_info_json_never_crashes_and_stays_fail_closed(daemon, info):
    d = daemon({"/_ping": _ok("OK"), "/info": _ok(info)})
    r = probe.probe_socket(d.path, http_ping=True)
    assert r["state"] == "reachable"
    assert r["http_error"] == "ValueError"
    assert r["daemon_rootless"] is None        # unknown, never guessed
    _assert_read_only(d)
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx())
    assert rep["exit_code"] == 1 and rep["daemon_rootful"] is None


class _SlowConnectThenStall(_StallSocket):
    """First socket: connect() succeeds after `first_delay` (most of the
    budget). Later sockets connect at once, then recv stalls up to the timeout
    it was given (as a real blocking socket would)."""
    first_delay = 0.25
    made = []

    def __init__(self, *a):
        super().__init__(*a)
        self.first = not type(self).made
        type(self).made.append(self)

    def connect(self, path):
        import time
        if self.first:
            time.sleep(self.first_delay)

    def sendall(self, data):
        pass

    def recv(self, n):
        self._stall()


def _timed_slow_probe(sockdir, monkeypatch, budget):
    """Run probe_socket where the reachability connect() blocks for 0.25s and
    every HTTP recv stalls until its timeout. Returns (report, elapsed, cls)."""
    import time
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", budget)
    cls = type("S", (_SlowConnectThenStall,), {"made": []})
    path = sockdir / "d.sock"
    path.touch()                                  # stat() must succeed
    t0 = time.monotonic()
    r = probe.probe_socket(str(path), http_ping=True, _socket=cls)
    return r, time.monotonic() - t0, cls


def test_reachability_and_http_share_one_deadline(sockdir, monkeypatch):
    """r19/r20: a deliberately SLOW blocking connect() (0.25s of a 0.3s budget)
    followed by a deliberately STALLING HTTP exchange. The TOTAL probe_socket
    wall time stays within ONE budget (+0.15s scheduling slack), because the
    HTTP exchanges only get the time the connect left over.

    Scope: this uses an injected socket double, so it pins the probe's
    timeout BOOKKEEPING (each step gets only the remaining time). The
    real-kernel proof is test_real_socket_two_exchanges_share_one_deadline;
    a real AF_UNIX connect in timeout mode cannot stall at all
    (test_real_full_backlog_probe_connect_fails_fast_and_not_clean)."""
    budget = 0.3
    r, elapsed, cls = _timed_slow_probe(sockdir, monkeypatch, budget)
    assert r["state"] == "reachable"
    assert r["http_error"] == "TimeoutError"
    assert r["daemon_rootless"] is None
    assert elapsed < budget + 0.15, f"probe_socket took {elapsed:.2f}s on a {budget}s budget"
    # Every HTTP socket was only ever given the time left after the slow connect.
    # The reachability connect() itself was given the shared deadline's
    # remaining time (never a fresh, separate HTTP_TIMEOUT reset).
    first = cls.made[0].timeouts
    assert first and all(0 < t <= budget for t in first), first
    later = [t for s in cls.made[1:] for t in s.timeouts]
    assert later and all(0 < t <= budget - cls.first_delay + 0.02 for t in later), later


def test_shared_deadline_check_is_not_blind(sockdir, monkeypatch):
    """Negative control: give each HTTP exchange a FRESH budget (the pre-r19
    behaviour) and the same slow connect + stall now takes well over one
    budget, so the bound in test_reachability_and_http_share_one_deadline
    would fail. Proves that test measures the shared deadline."""
    real = probe._http_over_unix

    def fresh_budget(path, req, **kw):
        kw.pop("deadline", None)                  # ignore the shared deadline
        return real(path, req, **kw)
    monkeypatch.setattr(probe, "_http_over_unix", fresh_budget)
    budget = 0.3
    r, elapsed, _ = _timed_slow_probe(sockdir, monkeypatch, budget)
    assert r["state"] == "reachable"
    assert elapsed >= budget + 0.15 + 0.1, f"control not slow enough: {elapsed:.2f}s"


# ── r22: the shared deadline on REAL kernel sockets (no fakes) ────────────────
# Measured on Linux: the probe always puts its socket in timeout mode, which
# Python implements as a NON-blocking OS socket. An AF_UNIX connect() to a
# listener whose backlog is full therefore fails at once with EAGAIN; it cannot
# hang. A truly blocking connect() WOULD hang (control test below). After a
# successful connect, the stalls that remain are real reads, and those are
# bounded by the one shared deadline.

# Full-backlog AF_UNIX semantics (listen(0) + EAGAIN on a non-blocking
# connect) are Linux kernel behaviour; the probe itself targets Linux/systemd.
_LINUX_ONLY = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                 reason="AF_UNIX full-backlog semantics are Linux-specific")

# Real-socket shared-deadline timings. Shared deadline: about BUDGET (ping uses
# PING_DELAY of it, /info gets the rest). Fresh budget per exchange: about
# PING_DELAY + BUDGET. The pass bound and the control floor each keep a wide
# margin (>=0.15s) from the value they bound.
REAL_BUDGET, REAL_PING_DELAY = 0.6, 0.5
REAL_SHARED_MAX = REAL_BUDGET + 0.15            # expected ~0.60s
REAL_CONTROL_MIN = REAL_BUDGET + 0.3            # expected ~1.10s


def _full_backlog_listener(path):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(0)
    fillers = []
    while True:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.setblocking(False)
        try:
            c.connect(str(path))
            fillers.append(c)
        except BlockingIOError:
            c.close()
            break
    assert fillers, "backlog never filled"
    return srv, fillers


@_LINUX_ONLY
def test_real_full_backlog_blocking_connect_really_blocks(sockdir):
    """Control: on this kernel a BLOCKING connect() to a full-backlog listener
    genuinely blocks, so the next test is not vacuous."""
    import threading, time
    path = sockdir / "full.sock"
    srv, fillers = _full_backlog_listener(path)
    done = threading.Event()

    def blocking_connect():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(path))
        except OSError:
            pass
        finally:
            s.close()
            done.set()
    th = threading.Thread(target=blocking_connect, daemon=True)
    th.start()
    try:
        assert not done.wait(0.3), "blocking connect did not block"
    finally:
        held = srv.accept()[0]              # free a slot: releases the connect
        assert done.wait(2)
        held.close()
        for c in fillers:
            c.close()
        srv.close()


@_LINUX_ONLY
def test_real_full_backlog_probe_connect_fails_fast_and_not_clean(sockdir):
    """The same real full-backlog listener: the probe's timeout-mode connect()
    returns at once (EAGAIN), never waits, and the result is never clean."""
    import time
    path = sockdir / "full.sock"
    srv, fillers = _full_backlog_listener(path)
    try:
        t0 = time.monotonic()
        r = probe.probe_socket(str(path), http_ping=True)
        elapsed = time.monotonic() - t0
    finally:
        for c in fillers:
            c.close()
        srv.close()
    assert elapsed < 0.1, f"probe waited {elapsed:.2f}s"
    # The exact errno is kernel-specific (EAGAIN/EWOULDBLOCK on current Linux;
    # it may surface differently elsewhere). The REQUIRED behaviour does not
    # depend on it: the probe returns fast, never reads the socket as safely
    # unreachable ("denied"/"absent"), and the report is never clean.
    # On Linux (this test is Linux-only) the connect error is classified as
    # state "error" with the errno NAME recorded; the name itself is not pinned.
    assert r["state"] == "error", r
    assert r.get("error") in set(errno.errorcode.values()), r
    # Exact fail-closed outcome. With nothing else wrong (agent not in the
    # docker group, both escape contexts clean), the report is INDETERMINATE:
    # exit 2, no violations, and this socket named in `indeterminate`. Exit 2
    # is a doctor FAIL (plan B3), so an unmeasurable socket is never clean.
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx())
    assert rep["exit_code"] == 2, rep
    assert rep["violations"] == [], rep
    assert rep["indeterminate"] == [f"direct:docker state='error' ({r['error']})"], rep


class _RealSlowDaemon:
    """A real AF_UNIX server: /_ping answers 200 after `ping_delay`, /info
    is read but never answered (connection held open). Real reads, real
    kernel blocking, no test doubles in the probe's I/O path."""

    def __init__(self, path, ping_delay):
        import threading
        self.path, self.ping_delay = str(path), ping_delay
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(8)
        self.srv.settimeout(0.05)
        self.stop, self.held, self.requests = threading.Event(), [], []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        import threading
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        self.held.append(conn)
        try:
            conn.settimeout(2)
            req = conn.recv(4096)
            if not req:
                return                        # the reachability connect()
            self.requests.append(req.split(b"\r\n", 1)[0].decode())
            if b"/_ping" in req:
                if self.stop.wait(self.ping_delay):
                    return
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                conn.close()
            # /info: never answered; held open until close()
        except OSError:
            pass

    def close(self):
        self.stop.set()
        self.thread.join(2)
        for c in self.held:
            try:
                c.close()
            except OSError:
                pass
        self.srv.close()


def _real_slow_probe(sockdir, monkeypatch, budget, ping_delay):
    import time
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", budget)
    d = _RealSlowDaemon(sockdir / "slow.sock", ping_delay)
    try:
        t0 = time.monotonic()
        r = probe.probe_socket(d.path, http_ping=True)
        return r, time.monotonic() - t0, list(d.requests)
    finally:
        d.close()


def test_real_socket_two_exchanges_share_one_deadline(sockdir, monkeypatch):
    """Real sockets end to end: /_ping takes 0.5s of the 0.6s budget, then
    /info stalls. The /info read only gets the ~0.1s left, so the WHOLE
    probe_socket call (connect + both exchanges) stays within one budget."""
    r, elapsed, reqs = _real_slow_probe(sockdir, monkeypatch, REAL_BUDGET,
                                        ping_delay=REAL_PING_DELAY)
    assert reqs == ["GET /_ping HTTP/1.0", "GET /info HTTP/1.0"], reqs
    assert r["state"] == "reachable" and r["ping_status"] == 200
    assert r["http_error"] == "TimeoutError" and r["daemon_rootless"] is None
    assert elapsed < REAL_SHARED_MAX, f"{elapsed:.2f}s on a {REAL_BUDGET}s budget"


def test_real_socket_shared_deadline_check_is_not_blind(sockdir, monkeypatch):
    """Negative control on the same real sockets: a FRESH budget per exchange
    (pre-r19) lets /info stall a full 0.6s after the 0.5s ping (~1.1s), well
    above REAL_SHARED_MAX (0.75s) that the test above enforces."""
    real = probe._http_over_unix

    def fresh_budget(path, req, **kw):
        kw.pop("deadline", None)
        return real(path, req, **kw)
    monkeypatch.setattr(probe, "_http_over_unix", fresh_budget)
    r, elapsed, reqs = _real_slow_probe(sockdir, monkeypatch, REAL_BUDGET,
                                        ping_delay=REAL_PING_DELAY)
    assert reqs == ["GET /_ping HTTP/1.0", "GET /info HTTP/1.0"], reqs
    assert REAL_CONTROL_MIN > REAL_SHARED_MAX
    assert elapsed >= REAL_CONTROL_MIN, f"control not slow enough: {elapsed:.2f}s"


# ── r26: unexpected HTTP exceptions; systemd-run timeout path ────────────────

@pytest.mark.parametrize("exc", [RuntimeError("x"), KeyError("k"), TypeError("t"),
                                 UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
                                 IndexError("i"), LookupError("l")],
                         ids=lambda e: e.__class__.__name__)
def test_unexpected_http_exception_never_aborts_and_stays_reachable(sockdir, monkeypatch, exc):
    """Any exception from the HTTP exchange, including types outside the
    usual OSError/ValueError family, is recorded; the probe returns a report
    with the socket still reachable and daemon facts unknown (fail closed)."""
    s = _listen(sockdir / "d.sock")
    try:
        def boom(*a, **k):
            raise exc
        monkeypatch.setattr(probe, "_http_over_unix", boom)
        r = probe.probe_socket(str(sockdir / "d.sock"), http_ping=True)
    finally:
        s.close()
    assert r["state"] == "reachable"
    assert r["http_error"] == exc.__class__.__name__
    assert r["daemon_rootless"] is None
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx())
    assert rep["exit_code"] == 1 and rep["daemon_rootful"] is None


def test_default_runner_real_timeout_returns_124():
    """The REAL subprocess timeout path of _default_runner: a child that
    outlives its timeout is killed and reported as rc 124, in bounded time."""
    import time
    t0 = time.monotonic()
    rc, out, err = probe._default_runner(
        [sys.executable, "-c", "import time; time.sleep(30)"], 1)
    elapsed = time.monotonic() - t0
    assert (rc, out, err) == (124, "", "timeout")
    assert elapsed < 5, f"timeout path took {elapsed:.1f}s"


@pytest.mark.parametrize("exposed", [False, True], ids=["not-in-group", "in-group"])
@pytest.mark.parametrize("which", ["restricted", "escape", "both"])
def test_systemd_run_timeout_makes_report_indeterminate(monkeypatch, which, exposed):
    """End to end through run_probe(): the timed-out transient unit goes through
    the REAL _default_runner timeout (a sleeping child stands in for a hung
    systemd-run). With the direct context clean, a timed-out unit whose
    context could matter makes the report INDETERMINATE (exit 2), never clean:
    the escape unit always matters; the restricted control matters when the
    agent is exposed. The one exit-0 case is a timed-out restricted control
    with no exposure and a measured, clean escape context."""
    calls = []

    def runner(argv, timeout):
        restricted = any(a.startswith("InaccessiblePaths=") for a in argv)
        name = "restricted" if restricted else "escape"
        calls.append(name)
        if which in (name, "both"):
            return probe._default_runner(
                [sys.executable, "-c", "import time; time.sleep(30)"], 1)
        return 0, json.dumps(ctx(nnp="1" if restricted else "0")), ""

    monkeypatch.setattr(probe, "inner_report", lambda: ctx())
    monkeypatch.setattr(probe, "identity_facts",
                        lambda: dict(ID if exposed else ID_NOT_IN_GROUP))
    rep = probe.run_probe(runner)
    assert calls == ["restricted", "escape"]
    timed_out = ["restricted", "escape"] if which == "both" else [which]
    for name in timed_out:
        c = rep["contexts"][name]
        assert c["ran"] is False and c["rc"] == 124 and c["error"] == "timeout", c
    assert rep["violations"] == []
    if which == "restricted" and not exposed:
        assert rep["exit_code"] == 0 and rep["restricted_control_effective"] is None, rep
    else:
        assert rep["exit_code"] == 2, rep
        assert any("did not run: timeout" in i for i in rep["indeterminate"]), rep


@pytest.mark.parametrize("out", ["[]", '"x"', "42", "null", "true"])
def test_non_object_inner_json_is_not_run(out):
    r = probe.run_in_transient_unit(lambda argv, t: (0, out, ""), [])
    assert r == {"ran": False, "rc": 0, "error": "inner output is not a JSON object"}


@_LINUX_ONLY
@pytest.mark.parametrize("case", ["accepts-never-replies", "full-backlog", "no-listener"])
def test_real_reachable_vs_error_contract_and_exit_codes(sockdir, monkeypatch, case):
    """r28: the state contract on REAL sockets, side by side, with everything
    else clean (agent not in the docker group, restricted and escape clean).
    - Connect succeeds but the HTTP exchange never completes: 'reachable',
      http_error recorded, exit 1 (access proven).
    - Connect fails with a non-permission error (full backlog: EAGAIN; a
      socket file with no listener: ECONNREFUSED): 'error', exit 2 (not
      determined). Never 0."""
    monkeypatch.setattr(probe, "HTTP_TIMEOUT", 0.3)
    path = sockdir / "c.sock"
    cleanup = []
    if case == "accepts-never-replies":
        d = _RealSlowDaemon(path, ping_delay=10)     # /_ping never answered in time
        cleanup.append(d.close)
    elif case == "full-backlog":
        srv, fillers = _full_backlog_listener(path)
        cleanup += [c.close for c in fillers] + [srv.close]
    else:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))                          # bound, never listening
        cleanup.append(srv.close)
    try:
        r = probe.probe_socket(str(path), http_ping=True)
    finally:
        for f in cleanup:
            f()
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx(nnp="0"))
    if case == "accepts-never-replies":
        assert r["state"] == "reachable" and r["http_error"] == "TimeoutError", r
        assert rep["exit_code"] == 1 and rep["violations"] == ["direct:docker"], rep
    else:
        assert r["state"] == "error", r
        assert r["error"] == ("EAGAIN" if case == "full-backlog" else "ECONNREFUSED"), r
        assert rep["exit_code"] == 2 and rep["violations"] == [], rep
        assert rep["indeterminate"] == [f"direct:docker state='error' ({r['error']})"], rep


def test_real_first_connect_ok_then_http_connect_refused_stays_reachable(sockdir):
    """r29: the reachability connect() SUCCEEDS on a real listener, which is
    then closed, so the HTTP exchange's OWN connect() is really refused by the
    kernel (ECONNREFUSED). Per the documented contract, reachability is decided
    by the first connect alone: the state stays 'reachable', the HTTP failure
    is recorded, daemon facts stay unknown, and classify() reports a violation
    (exit 1)."""
    path = sockdir / "once.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    connects = []

    class CloseListenerAfterFirstConnect(socket.socket):
        """The REAL socket; after the first successful connect() it closes the
        listener, so every later connect() hits a real, unlistened socket."""
        def connect(self, addr):
            try:
                r = super().connect(addr)
                connects.append("ok")
                return r
            except OSError as e:
                connects.append(errno.errorcode.get(e.errno, str(e.errno)))
                raise
            finally:
                if len(connects) == 1:
                    srv.close()
    try:
        r = probe.probe_socket(str(path), http_ping=True,
                               _socket=CloseListenerAfterFirstConnect)
    finally:
        srv.close()
    assert connects == ["ok", "ECONNREFUSED"], connects
    assert r["state"] == "reachable", r
    assert r["http_error"] == "ConnectionRefusedError", r
    assert r["daemon_rootless"] is None and "ping_status" not in r, r
    rep = probe.classify(ID_NOT_IN_GROUP, {"no_new_privs": "1", "sockets": {
        "docker": r, "containerd": {"state": "absent"}}}, ctx(), ctx(nnp="0"))
    assert rep["exit_code"] == 1 and rep["violations"] == ["direct:docker"], rep


# ── r30: evidence provenance (commit + file hashes + cycle id) ────────────────

_REAL_PROVENANCE = capture._provenance
_CLEAN_PROV = {"commit": "a" * 40, "sources_clean": True,
               "sha256": {s: "b" * 64 for s in capture.SOURCES}}


@pytest.fixture(autouse=True)
def _stub_provenance(monkeypatch):
    """Generator unit tests must not depend on the worktree's git state; the
    real _provenance() is tested directly below."""
    monkeypatch.setattr(capture, "_provenance", lambda: dict(_CLEAN_PROV))


def test_real_provenance_names_head_and_true_file_hashes():
    import hashlib, subprocess
    prov = _REAL_PROVENANCE()
    head = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert prov["commit"] == head and len(head) == 40
    assert set(prov["sha256"]) == set(capture.SOURCES)
    for s, h in prov["sha256"].items():
        assert h == hashlib.sha256((REPO_ROOT / s).read_bytes()).hexdigest()
    assert isinstance(prov["sources_clean"], bool)


@pytest.mark.parametrize("prov", [
    {"commit": None, "sources_clean": True, "sha256": {}},
    {"commit": "a" * 40, "sources_clean": False, "sha256": {}},
    {"commit": "short", "sources_clean": True, "sha256": {}},
    {},
], ids=["no-commit", "dirty-sources", "bad-commit", "empty"])
def test_generator_refuses_without_provenance(tmp_path, monkeypatch, prov):
    out = tmp_path / "evidence.md"
    out.write_text("PREVIOUS RECORD")
    monkeypatch.setattr(capture, "_provenance", lambda: prov)
    ran = []
    monkeypatch.setattr(capture, "_load_probe", lambda: ran.append(1) or _FakeProbe)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", "PASSED", "console"))
    assert capture.main([str(out)]) == 6
    assert out.read_text() == "PREVIOUS RECORD" and ran == []


def test_real_provenance_reports_dirty_source(tmp_path):
    """Against a throwaway git repo laid out like this one: a committed source
    is clean; modifying it makes sources_clean False."""
    import shutil, subprocess
    repo = tmp_path / "r"
    for s in capture.SOURCES:
        (repo / s).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / s, repo / s)
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,
                                  capture_output=True, text=True)
    g("init", "-q")
    g("add", "-A")
    g("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
    here = capture.HERE
    try:
        capture.HERE = repo / "ops" / "scripts" / "security"
        clean = _REAL_PROVENANCE()
        (repo / capture.SOURCES[0]).write_text("# modified\n")
        dirty = _REAL_PROVENANCE()
    finally:
        capture.HERE = here
    assert clean["sources_clean"] is True and len(clean["commit"]) == 40
    assert dirty["sources_clean"] is False


def test_generator_records_provenance_and_cycle_id(tmp_path, monkeypatch):
    out = tmp_path / "evidence.md"
    monkeypatch.setattr(capture, "_load_probe", lambda: _FakeProbe)
    monkeypatch.setattr(capture, "_run_live_test", lambda: ("cmd", "PASSED", "console"))
    assert capture.main([str(out), "--cycle-id", "15428"]) == 0
    text = out.read_text()
    assert "- Governance cycle: 15428" in text
    assert f"Source commit (the code that produced this record): `{'a' * 40}`" in text
    for s in capture.SOURCES:
        assert f"| `{s}` | `{'b' * 64}` |" in text


@pytest.mark.parametrize("argv", [[], ["a", "b"], ["o", "--cycle-id"],
                                  ["o", "--cycle-id", "x"], ["o", "--cycle", "1"]])
def test_generator_usage_errors(argv):
    assert capture.main(argv) == 2


@pytest.mark.parametrize("ctx_name", ["direct", "escape"])
def test_real_socket_vanishing_between_stat_and_connect_is_not_absent(sockdir, ctx_name):
    """r31: stat() finds a real listening socket; the path is then removed
    before connect(), which really fails with ENOENT. The socket existed during
    measurement, so this must NOT read as 'absent' (safe): it is 'error', and
    the report is indeterminate (exit 2), never clean, in direct or escape."""
    path = sockdir / "vanish.sock"
    srv = _listen(path)

    class UnlinkBeforeConnect(socket.socket):
        """The REAL socket; removes the path just before connecting."""
        def connect(self, addr):
            os.unlink(addr)
            return super().connect(addr)
    try:
        r = probe.probe_socket(str(path), http_ping=True, _socket=UnlinkBeforeConnect)
    finally:
        srv.close()
    assert "mode" in r                                  # stat() did succeed
    assert r["state"] == "error" and r["error"] == "ENOENT", r
    assert r["note"] == "present at stat, gone at connect"
    measured = {"no_new_privs": "1", "sockets": {"docker": r,
                                                 "containerd": {"state": "absent"}}}
    clean = ctx(docker="absent", containerd="absent")
    if ctx_name == "direct":
        rep = probe.classify(ID_NOT_IN_GROUP, measured, ctx(), dict(clean, no_new_privs="0"))
    else:
        measured["ran"], measured["no_new_privs"] = True, "0"
        rep = probe.classify(ID_NOT_IN_GROUP, clean, ctx(), measured)
    assert rep["violations"] == [] and rep["exit_code"] == 2, rep
    assert rep["indeterminate"] == [f"{ctx_name}:docker state='error' (ENOENT)"], rep

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
