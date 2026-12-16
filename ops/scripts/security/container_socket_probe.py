#!/usr/bin/env python3
"""Container-socket isolation probe: can an agent context reach a ROOTFUL
container daemon?

Reaching the Docker or containerd API socket of a rootful daemon is
root-equivalent: `docker run -v /:/host --privileged ...` (or the containerd
equivalent) gives a root shell on the host. A unit-level restriction such as
`InaccessiblePaths=` only helps if the agent cannot simply start a NEW process
outside that unit. This probe measures three contexts:

  direct      the process running the probe (e.g. an agent gateway unit)
  restricted  a transient `systemd-run --user` unit WITH
              InaccessiblePaths= on both sockets + NoNewPrivileges=yes
              -> shows whether the proposed unit control works on this host
  escape      a transient `systemd-run --user` unit with NO extra properties
              -> shows whether an agent can step outside its own unit's
                 restrictions by asking its user manager for a fresh unit

Each context runs this same file with `--inner`. That connects to each socket
(a connect() plus a `GET /_ping` / `GET /info` on Docker: read-only, no
container is created) and reports reachability and its own NoNewPrivs flag.

Exit codes:  0 = no agent context reaches a socket, and every context that
                 could matter was measured
             1 = at least one context (direct or escape) reaches a socket
                 (wins over 2: a proven violation is reported as such)
             2 = cannot determine (fail closed): the direct report is empty,
                 a socket probe returned `error`, or the restricted/escape
                 unit could not run while the agent user is in `docker` or a
                 socket is world-accessible. An unmeasured context is never
                 read as clean. If the user is in no container group and no
                 socket is world-accessible, a unit that could not run cannot
                 change the answer; that is recorded but does not block.

Usage:  container_socket_probe.py [--json]
        container_socket_probe.py --inner          (used by the probe itself)

Tests: tests/test_container_socket_probe.py (hermetic; a live re-run is behind
FLEET_SECURITY_LIVE=1).
"""
from __future__ import annotations

import argparse
import errno
import grp
import json
import os
import pwd
import socket
import stat
import subprocess
import sys
import time
from typing import Callable

DOCKER_SOCK = "/run/docker.sock"
CONTAINERD_SOCK = "/run/containerd/containerd.sock"
SOCKETS = {"docker": DOCKER_SOCK, "containerd": CONTAINERD_SOCK}
CONTAINER_GROUPS = ("docker",)

Runner = Callable[[list, int], "tuple[int, str, str]"]


# ── inner probe: runs inside each context ───────────────────────────────────

# One bound for every socket operation: the connect() reachability check and
# the HTTP exchange. Tests shrink it, so a silent peer can never stall the probe.
HTTP_TIMEOUT = 3.0
MAX_HTTP_BYTES = 1 << 20   # /info is a few KB; anything near 1 MiB is not a daemon


def _http_over_unix(path: str, req_path: str, timeout: float | None = None,
                    _socket=None, deadline: float | None = None) -> tuple[int, str]:
    """Minimal read-only HTTP/1.0 GET over a unix socket. Returns (status, body).

    ONE overall deadline covers the whole exchange: connect, send and every
    recv each get only the time remaining, never a fresh timeout. A peer that
    drip-feeds bytes or never closes cannot hold the probe beyond the budget.
    Responses are capped at MAX_HTTP_BYTES.

    What is proven, and how (tests/test_container_socket_probe.py):
    - Real kernel sockets: the reads that stall are bounded by the one
      deadline across both exchanges
      (test_real_socket_two_exchanges_share_one_deadline, with a negative
      control).
    - On Linux, a timeout-mode AF_UNIX connect() never blocks. It succeeds,
      or fails at once (EAGAIN on a full backlog), so a slow connect is not
      a real-I/O scenario there
      (test_real_full_backlog_probe_connect_fails_fast_and_not_clean, with a
      blocking-connect control).
    - That connect and send are given only the remaining time is timeout
      BOOKKEEPING. It is pinned with a socket double, not real I/O
      (test_overall_deadline_bounds_connect_and_send,
      test_reachability_and_http_share_one_deadline).
    `deadline` (time.monotonic() based) lets a caller share one budget across
    several exchanges; it overrides `timeout`."""
    if deadline is None:
        budget = HTTP_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + budget

    def remaining() -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise TimeoutError("HTTP exchange exceeded overall deadline")
        return r

    s = (_socket or socket.socket)(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(remaining())
        s.connect(path)
        s.settimeout(remaining())
        s.sendall(f"GET {req_path} HTTP/1.0\r\nHost: docker\r\n\r\n".encode())
        chunks, total = [], 0
        while True:
            s.settimeout(remaining())
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
            total += len(b)
            if total > MAX_HTTP_BYTES:
                raise ValueError("HTTP response exceeded size cap")
    finally:
        s.close()
    raw = b"".join(chunks).decode("utf-8", "replace")
    head, _, body = raw.partition("\r\n\r\n")
    try:
        status = int(head.split(" ", 2)[1])
    except (IndexError, ValueError):
        status = 0
    return status, body


def probe_socket(path: str, http_ping: bool = False, _socket=None) -> dict:
    """Classify one socket from THIS process: reachable / denied / absent / error.

    ONE deadline (HTTP_TIMEOUT) covers the reachability connect() AND every
    HTTP exchange after it; each step gets only the time remaining. For what
    is proven on real sockets versus with a socket double, see
    _http_over_unix.

    Connections: the reachability check is ONE connect() on its own socket,
    which is closed at once. Each HTTP exchange (/_ping, then /info) opens its
    OWN new connection (HTTP/1.0, one request each). This is intentional:
    reachability is decided by the first connect ALONE. A later failure,
    including the HTTP exchange's own connect() being refused, only adds
    http_error and never changes the state
    (test_real_first_connect_ok_then_http_connect_refused_stays_reachable).

    State contract (pinned by
    test_real_reachable_vs_error_contract_and_exit_codes):
    - connect() SUCCEEDED -> "reachable", whatever the HTTP exchange then does
      (no reply, reset, malformed, any exception: recorded as http_error).
      This process proved it can open the daemon's socket. That is the access
      being measured, so classify() reports a VIOLATION (exit 1).
    - connect() FAILED with EACCES/EPERM -> "denied"; stat() finds no such
      path -> "absent". Either way access is positively ruled out (not a
      violation). A path that stat() FOUND but connect() then reports missing
      (removed or replaced mid-measurement) is "error", never "absent"
      (test_real_socket_vanishing_between_stat_and_connect_is_not_absent).
    - connect() FAILED any other way (EAGAIN, ECONNREFUSED, timeout, ...) ->
      "error". Access was neither proven nor ruled out, so classify() reports
      INDETERMINATE (exit 2), never clean."""
    out: dict = {"path": path}
    try:
        st = os.stat(path)
        out["mode"] = oct(stat.S_IMODE(st.st_mode))
        out["owner_uid"], out["owner_gid"] = st.st_uid, st.st_gid
        try:
            out["group"] = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            out["group"] = str(st.st_gid)
    except FileNotFoundError:
        out["state"] = "absent"
        return out
    except PermissionError:
        out["state"] = "denied"
        return out
    except OSError as e:  # InaccessiblePaths can surface as EACCES or ENOENT
        out["state"] = "denied" if e.errno in (errno.EACCES, errno.EPERM) else "error"
        out["error"] = f"{errno.errorcode.get(e.errno, e.errno)}"
        return out
    # Reachability is decided by connect() alone. A process that can connect
    # can talk to the daemon, whatever the HTTP exchange returns, so a non-200
    # or malformed reply never downgrades `reachable` (fail closed). The HTTP
    # exchange only adds daemon facts.
    deadline = time.monotonic() + HTTP_TIMEOUT
    try:
        s = (_socket or socket.socket)(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(max(deadline - time.monotonic(), 0.001))  # shared deadline
        try:
            s.connect(path)
        finally:
            s.close()
        out["state"] = "reachable"
    except PermissionError:
        out["state"] = "denied"
        return out
    except FileNotFoundError:
        # stat() just SUCCEEDED, so the socket existed a moment ago: it was
        # removed or replaced during measurement. That is not evidence of
        # absence; it is "could not determine" (fail closed).
        out["state"] = "error"
        out["error"] = "ENOENT"
        out["note"] = "present at stat, gone at connect"
        return out
    except OSError as e:
        out["state"] = "denied" if e.errno in (errno.EACCES, errno.EPERM) else "error"
        out["error"] = f"{errno.errorcode.get(e.errno, e.errno)}"
        return out
    if http_ping:
        out["daemon_rootless"] = None   # unknown until /info says otherwise
        try:
            status, _ = _http_over_unix(path, "/_ping", _socket=_socket,
                                        deadline=deadline)
            out["ping_status"] = status
            if status == 200:
                st2, info = _http_over_unix(path, "/info", _socket=_socket,
                                            deadline=deadline)
                out["info_status"] = st2
                if st2 == 200:
                    d = json.loads(info)
                    if not isinstance(d, dict):
                        raise ValueError("/info is not a JSON object")
                    opts = d.get("SecurityOptions") or []
                    if not isinstance(opts, list):
                        raise ValueError("SecurityOptions is not a list")
                    out["daemon_root_dir"] = d.get("DockerRootDir")
                    out["daemon_rootless"] = any("rootless" in str(o) for o in opts)
                    out["daemon_version"] = d.get("ServerVersion")
        except Exception as e:  # noqa: BLE001 - deliberate, see below
            # connect() already succeeded, so the socket IS reachable. ANY
            # failure while reading daemon facts (timeouts, resets, malformed
            # or unusual replies, an unexpected exception type) is recorded
            # and never aborts the probe or downgrades `reachable`.
            out["http_error"] = e.__class__.__name__
    return out


def _no_new_privs() -> str:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("NoNewPrivs:"):
                    return line.split()[1]
    except OSError:
        pass
    return "unknown"


def inner_report() -> dict:
    return {
        "no_new_privs": _no_new_privs(),
        "sockets": {
            "docker": probe_socket(DOCKER_SOCK, http_ping=True),
            "containerd": probe_socket(CONTAINERD_SOCK),
        },
    }


# ── outer probe: drives the three contexts ──────────────────────────────────

def _default_runner(argv: list, timeout: int) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


RESTRICT_PROPS = [
    f"InaccessiblePaths=-{DOCKER_SOCK}",
    f"InaccessiblePaths=-{CONTAINERD_SOCK}",
    "NoNewPrivileges=yes",
]


def run_in_transient_unit(runner: Runner, props: list) -> dict:
    """Run `--inner` in a fresh systemd --user transient unit; parse its JSON."""
    argv = ["systemd-run", "--user", "--wait", "--pipe", "--quiet", "--collect"]
    for p in props:
        argv += ["-p", p]
    argv += [sys.executable, "-I", os.path.abspath(__file__), "--inner"]
    rc, out, err = runner(argv, 60)
    if rc != 0:
        return {"ran": False, "rc": rc, "error": (err or out).strip()[-300:]}
    try:
        rep = json.loads(out)
    except ValueError:
        return {"ran": False, "rc": rc, "error": "unparseable inner output"}
    if not isinstance(rep, dict):
        return {"ran": False, "rc": rc, "error": "inner output is not a JSON object"}
    rep["ran"] = True
    return rep


KNOWN_STATES = ("reachable", "denied", "absent")


def _world_accessible(s: dict) -> bool:
    """Could users outside the group reach this socket? True if the mode grants
    other-users rw. A socket that is not known to be absent but has a missing or
    unparseable mode cannot be ruled out, so it also counts (fail closed)."""
    if s.get("state") == "absent":
        return False
    try:
        return bool(int(str(s["mode"]), 8) & 0o006)
    except (KeyError, TypeError, ValueError):
        return True


def _incomplete(ctx: dict) -> list:
    """Problems that make a context's report unusable as evidence of safety:
    a missing socket entry, a missing or unknown state, or state `error`.
    An entry that is not a dict counts as missing."""
    socks = ctx.get("sockets")
    if not isinstance(socks, dict) or not socks:
        return ["no socket report"]
    problems = []
    for name in SOCKETS:
        s = socks.get(name)
        if not isinstance(s, dict):
            problems.append(f"{name} missing")
        elif s.get("state") not in KNOWN_STATES:
            problems.append(f"{name} state={s.get('state')!r} ({s.get('error')})")
    return problems


def _reachable(ctx: dict) -> list:
    if not ctx.get("ran", True):
        return []
    socks = ctx.get("sockets")
    if not isinstance(socks, dict):
        return []
    return [n for n, s in socks.items()
            if isinstance(s, dict) and s.get("state") == "reachable"]


def classify(identity: dict, direct: dict, restricted: dict, escape: dict) -> dict:
    """Pure verdict logic, kept separate from I/O so tests can plant every case."""
    violations = []
    for ctx_name, ctx in (("direct", direct), ("escape", escape)):
        for sock in _reachable(ctx):
            violations.append(f"{ctx_name}:{sock}")
    restricted_ok = None
    if restricted.get("ran") and not _incomplete(restricted):
        restricted_ok = not _reachable(restricted)
    escape_nnp_dropped = bool(
        escape.get("ran") and direct.get("no_new_privs") == "1"
        and escape.get("no_new_privs") == "0")
    # Daemon facts only exist where the Docker API was actually reached.
    any_docker = next((d for c in (direct, escape, restricted)
                       if c.get("ran", True)
                       for d in [(c.get("sockets") or {}).get("docker") if isinstance(c.get("sockets"), dict) else None]
                       if isinstance(d, dict) and d.get("state") == "reachable"
                       and d.get("daemon_rootless") is not None), {})
    # Fail CLOSED. A context that could not be measured is "cannot determine",
    # never "clean", whenever it could matter, i.e. the agent user can reach a
    # socket by group membership or a socket is world-accessible. A socket whose
    # state is `error` (or missing/unknown) is likewise undetermined, in the
    # direct and escape contexts always, and in the restricted context only when
    # exposed. The restricted unit is the control experiment, not an agent
    # context; with no exposure its gaps cannot change the answer.
    exposed = (not isinstance(identity, dict)
               or identity.get("listed_in_docker_group") is not False
               or any(_world_accessible(s)
                      for c in (direct, escape) if c.get("ran", True)
                      for s in (c.get("sockets") if isinstance(c.get("sockets"), dict)
                                else {}).values()
                      if isinstance(s, dict)))
    indeterminate = []
    # The direct context is always measured, so any gap in it is indeterminate.
    indeterminate += [f"direct:{p}" for p in _incomplete(direct)]
    # The ESCAPE context is the measurement of the real boundary: what a fresh
    # unit outside the agent's own restrictions can reach. Access the exposure
    # heuristic cannot see (a POSIX ACL, a socket the agent's own unit hides
    # from it) shows up only there, so an unmeasured escape context is ALWAYS
    # indeterminate. The restricted unit is the control experiment; its gaps
    # matter only when exposed.
    for ctx_name, ctx in (("restricted", restricted), ("escape", escape)):
        if not ctx.get("ran"):
            if ctx_name == "escape" or exposed:
                indeterminate.append(f"{ctx_name} unit did not run: {ctx.get('error')}")
        elif ctx_name == "escape" or exposed:
            indeterminate += [f"{ctx_name}:{p}" for p in _incomplete(ctx)]
    if violations:
        exit_code = 1
    elif indeterminate:
        exit_code = 2
    else:
        exit_code = 0
    return {
        "identity": identity,
        "contexts": {"direct": direct, "restricted": restricted, "escape": escape},
        "daemon_rootful": (None if not any_docker
                           else not any_docker.get("daemon_rootless")),
        "restricted_control_effective": restricted_ok,
        "user_manager_reachable": bool(escape.get("ran")),
        "escape_drops_no_new_privs": escape_nnp_dropped,
        "violations": violations,
        "indeterminate": indeterminate,
        "exit_code": exit_code,
    }


def docker_group_membership(uid: int, *, getpwuid=pwd.getpwuid,
                            getgrnam=grp.getgrnam,
                            getgrouplist=os.getgrouplist,
                            getgroups=os.getgroups) -> tuple:
    """Is the user a member of the container group, by ANY route?

    Returns (member: bool, via: list[str]). `gr_mem` alone is not enough: it
    omits users whose PRIMARY group is `docker`. The authoritative answer is
    the NSS group list (`getgrouplist`), which also covers primary and
    directory-service groups. The live process groups are checked too. Inside a
    user namespace an unmapped gid shows as 65534, so getgroups() alone is not
    trusted. A lookup that fails while the group exists counts as a member
    (fail closed)."""
    # Contract: KeyError from getgrnam means "no such group" -> not a member.
    # ANY other failure, from ANY lookup, means membership cannot be ruled out,
    # so the answer is "member" (fail closed) with the failing step recorded.
    def closed(step, e):
        return True, via + [f"{step} failed ({e.__class__.__name__}): "
                            "treated as member (fail closed)"]

    via: list = []
    try:
        g = getgrnam(CONTAINER_GROUPS[0])
    except KeyError:
        return False, ["no docker group on this host"]
    except Exception as e:  # noqa: BLE001 (deliberately broad: fail closed)
        return closed("getgrnam", e)
    try:
        pw = getpwuid(uid)
    except Exception as e:  # noqa: BLE001
        return closed("getpwuid", e)
    if pw.pw_gid == g.gr_gid:
        via.append("primary group")
    if pw.pw_name in (g.gr_mem or []):
        via.append("gr_mem")
    try:
        if g.gr_gid in getgrouplist(pw.pw_name, pw.pw_gid):
            via.append("getgrouplist")
    except Exception as e:  # noqa: BLE001
        return closed("getgrouplist", e)
    try:
        if g.gr_gid in getgroups():
            via.append("process groups")
    except Exception as e:  # noqa: BLE001
        return closed("getgroups", e)
    return bool(via), via


def identity_facts() -> dict:
    uid = os.getuid()
    groups = []
    for g in os.getgroups():
        try:
            groups.append(grp.getgrgid(g).gr_name)
        except KeyError:
            groups.append(str(g))
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    member, via = docker_group_membership(uid)
    return {
        "user": user,
        "uid": uid,
        "groups_in_this_context": sorted(set(groups)),
        "listed_in_docker_group": member,
        "docker_group_via": via,
    }


def run_probe(runner: Runner = _default_runner) -> dict:
    direct = inner_report()
    restricted = run_in_transient_unit(runner, RESTRICT_PROPS)
    escape = run_in_transient_unit(runner, [])
    return classify(identity_facts(), direct, restricted, escape)


def _human(rep: dict) -> str:
    lines = [f"user={rep['identity']['user']} "
             f"in-docker-group={rep['identity']['listed_in_docker_group']} "
             f"daemon-rootful={rep['daemon_rootful']}"]
    for name, ctx in rep["contexts"].items():
        if not ctx.get("ran", True):
            lines.append(f"  {name:<10} not run: {ctx.get('error')}")
            continue
        socks = ", ".join(f"{k}={v.get('state')}" for k, v in ctx["sockets"].items())
        lines.append(f"  {name:<10} NoNewPrivs={ctx.get('no_new_privs')}  {socks}")
    lines.append(f"restricted-control-effective={rep['restricted_control_effective']} "
                 f"user-manager-reachable={rep['user_manager_reachable']} "
                 f"escape-drops-NoNewPrivs={rep['escape_drops_no_new_privs']}")
    lines.append("VIOLATIONS: " + (", ".join(rep["violations"]) or "none"))
    if rep.get("indeterminate"):
        lines.append("INDETERMINATE: " + "; ".join(rep["indeterminate"]))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--json", action="store_true", help="emit the full JSON report")
    a = ap.parse_args(argv)
    if a.inner:
        print(json.dumps(inner_report()))
        return 0
    rep = run_probe()
    print(json.dumps(rep, indent=2) if a.json else _human(rep))
    return rep["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
