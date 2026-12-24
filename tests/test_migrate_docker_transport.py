"""The schema migration runners must never stop on an `sg docker` password prompt.

Incident (2026-12-24, host esther, operator-run `fleet-update.sh`): the update
stopped at `Applying mycortex migrations…` on a bare `Password:` prompt, and
after Enter failed with `psql failed (rc=1): Invalid password.` That text is
`sg`'s, not Postgres's. Cause: each runner chose the `sg docker` wrapper with
`"docker" not in os.getgroups()`. os.getgroups() returns numeric gids, so the
test was always true and every non-root Linux run went through `sg`. For a user
who is not listed in the docker group, `sg` asks for a group password that does
not exist; in an unattended update that is a hang.

Contract pinned here, for all four runners (ops/services/{mycortex,
mycortex-mem,tasks,learnings}/migrate.py), each of which carries its own copy
of `_sg_docker_helps` because they deploy as standalone scripts:

  - `sg docker` is used ONLY when the user is listed in the docker group but
    the process lacks the gid (stale login session) and `sg` is installed;
  - every other case runs plain `docker exec`, which fails at once with the
    daemon's own error instead of prompting;
  - the four copies stay identical.

Known-bad case: point the test at the pre-fix runners and it fails —
  d=$(mktemp -d); for s in mycortex mycortex-mem tasks learnings; do
    mkdir -p "$d/$s"; git show c22d81cfd:ops/services/$s/migrate.py > "$d/$s/migrate.py"; done
  FLEET_MIGRATE_SERVICES_DIR="$d" pytest -q tests/test_migrate_docker_transport.py

Run: pytest -q tests/test_migrate_docker_transport.py
"""

from __future__ import annotations

import grp
import importlib.util
import inspect
import os
import platform
import pwd
import shutil
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SERVICES = Path(os.environ.get("FLEET_MIGRATE_SERVICES_DIR", REPO / "ops" / "services"))
RUNNERS = ("mycortex", "mycortex-mem", "tasks", "learnings")

DOCKER_GID = 987
USER = "agent"


def _load(service: str):
    path = SERVICES / service / "migrate.py"
    assert path.is_file(), f"runner missing: {path}"
    spec = importlib.util.spec_from_file_location(
        f"migrate_under_test_{service.replace('-', '_')}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _host(monkeypatch, module, *, system="Linux", docker_group=True, members=(),
          groups=(1000,), euid=1000, egid=1000, sg=True):
    """Fake one host: OS, the docker group and who is in it, this process's ids."""
    monkeypatch.setattr(platform, "system", lambda: system)

    def getgrnam(name):
        if name == "docker" and docker_group:
            return types.SimpleNamespace(gr_name="docker", gr_gid=DOCKER_GID,
                                         gr_mem=list(members))
        raise KeyError(name)

    monkeypatch.setattr(grp, "getgrnam", getgrnam)
    monkeypatch.setattr(os, "getgroups", lambda: list(groups))
    monkeypatch.setattr(os, "geteuid", lambda: euid)
    monkeypatch.setattr(os, "getegid", lambda: egid)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_name=USER))
    monkeypatch.setattr(shutil, "which",
                        lambda name, *a, **k: f"/usr/bin/{name}" if (name != "sg" or sg) else None)
    if hasattr(module, "_docker_bin"):
        monkeypatch.setattr(module, "_docker_bin", lambda: "docker")
    return module._psql_base("mycortex")


@pytest.mark.parametrize("service", RUNNERS)
def test_user_outside_docker_group_gets_no_sg_prompt(monkeypatch, service):
    """The esther case: not listed, gid absent. sg here means a password prompt."""
    cmd = _host(monkeypatch, _load(service), members=(), groups=(1000,))
    assert cmd[0] != "sg", f"{service}: sg would prompt for a group password: {cmd}"
    assert cmd[:2] == ["docker", "exec"]


@pytest.mark.parametrize("service", RUNNERS)
def test_process_already_in_docker_group_uses_plain_docker(monkeypatch, service):
    """gids are numbers: holding the docker gid must be recognised."""
    cmd = _host(monkeypatch, _load(service), members=(USER,), groups=(1000, DOCKER_GID))
    assert cmd[:2] == ["docker", "exec"], f"{service}: {cmd}"


@pytest.mark.parametrize("service", RUNNERS)
def test_docker_as_primary_group_uses_plain_docker(monkeypatch, service):
    cmd = _host(monkeypatch, _load(service), groups=(1000,), egid=DOCKER_GID)
    assert cmd[:2] == ["docker", "exec"], f"{service}: {cmd}"


@pytest.mark.parametrize("service", RUNNERS)
def test_listed_member_with_stale_session_uses_sg(monkeypatch, service):
    """The one case sg works without a prompt: listed, but the gid is not held yet."""
    cmd = _host(monkeypatch, _load(service), members=(USER,), groups=(1000,))
    assert cmd[:3] == ["sg", "docker", "-c"], f"{service}: {cmd}"
    assert "docker exec -i mycortex-postgres psql" in cmd[3]


@pytest.mark.parametrize("service", RUNNERS)
@pytest.mark.parametrize("host", [
    dict(members=(USER,), groups=(1000,), sg=False),      # listed, but no sg binary
    dict(members=(USER,), groups=(1000,), euid=0),        # root
    dict(docker_group=False),                             # rootless / no group
    dict(system="Darwin", members=(USER,), groups=(1000,)),  # Docker Desktop
], ids=["no-sg-binary", "root", "no-docker-group", "macos"])
def test_plain_docker_everywhere_else(monkeypatch, service, host):
    cmd = _host(monkeypatch, _load(service), **host)
    assert cmd[:2] == ["docker", "exec"], f"{service}: {cmd}"


def test_no_runner_compares_a_group_name_to_gids():
    """The exact defect: a name can never be `in` a list of numeric gids."""
    for service in RUNNERS:
        src = (SERVICES / service / "migrate.py").read_text()
        assert '"docker" not in os.getgroups()' not in src, service
        assert '"docker" in os.getgroups()' not in src, service


def test_the_four_copies_are_identical():
    """Standalone deploy means four copies; a fix to one must reach all four."""
    sources = {s: inspect.getsource(_load(s)._sg_docker_helps) for s in RUNNERS}
    first = sources[RUNNERS[0]]
    drifted = [s for s, src in sources.items() if src != first]
    assert not drifted, f"_sg_docker_helps differs in: {drifted}"
