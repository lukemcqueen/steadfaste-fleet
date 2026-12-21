"""Behavioural tests for ops/install/deploy/nginx/fleet-htpasswd-deploy.

The helper insists on root. The tests shadow `id` and `chown` on PATH (sudo
pins PATH to secure_path in production, so this is not an attack surface) and
point the stage dir / destination at tmp paths owned by the test user, with
SUDO_UID set to that user - the same ownership shape as a real sudo run.
"""
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HELPER = (
    Path(__file__).resolve().parent.parent
    / "ops/install/deploy/nginx/fleet-htpasswd-deploy"
)
GOOD = "agent1:$apr1$abcdefgh$0123456789abcdefghijkl\n"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash helper")


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "id").write_text('#!/bin/sh\n[ "$1" = "-u" ] && echo 0 || exec /usr/bin/id "$@"\n')
    # chown shim records its target so tests can assert the group chosen
    (bindir / "chown").write_text(
        f'#!/bin/sh\necho "$1" > "{tmp_path}/chown.log"\n'
        '[ -n "$FAKE_CHOWN_FAIL" ] && exit 1\nexit 0\n'
    )
    # stat shim: report a fake group for DEST when asked for a group name
    real_stat = subprocess.run(
        ["which", "stat"], capture_output=True, text=True
    ).stdout.strip()
    (bindir / "stat").write_text(
        '#!/bin/sh\ncase "$*" in *%G*|*%Sg*)\n'
        '  if [ -n "$FAKE_DEST_GROUP" ]; then echo "$FAKE_DEST_GROUP"; exit 0; fi;;\n'
        f'esac\nexec {real_stat} "$@"\n'
    )
    for f in bindir.iterdir():
        f.chmod(0o755)
    stage = tmp_path / "stage"
    stage.mkdir()
    stage.chmod(0o755)
    dest_dir = tmp_path / "nginx"
    dest_dir.mkdir()
    return {
        "stage": stage,
        "dest": dest_dir / ".hermes-htpasswd",
        "env": {
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "SUDO_UID": str(os.getuid()),
            "FLEET_HTPASSWD_STAGE_DIR": str(stage),
            "FLEET_HTPASSWD_DEST": str(dest_dir / ".hermes-htpasswd"),
        },
    }


def run(env):
    return subprocess.run(
        ["bash", str(HELPER)], env=env["env"], capture_output=True, text=True
    )


def stage_file(env, text=GOOD):
    f = env["stage"] / "htpasswd"
    f.write_text(text)
    f.chmod(0o600)
    return f


def test_good_file_installs_as_0640(env):  # positive control
    stage_file(env)
    r = run(env)
    assert r.returncode == 0, r.stderr
    assert env["dest"].read_text() == GOOD
    assert stat.S_IMODE(env["dest"].stat().st_mode) == 0o640


def test_refuses_symlink(env):
    target = env["stage"].parent / "elsewhere"
    target.write_text(GOOD)
    (env["stage"] / "htpasswd").symlink_to(target)
    r = run(env)
    assert r.returncode != 0 and "symlink" in r.stderr
    assert not env["dest"].exists()


def test_refuses_hardlink(env):
    f = stage_file(env)
    os.link(f, env["stage"].parent / "second-name")
    r = run(env)
    assert r.returncode != 0 and "hard links" in r.stderr
    assert not env["dest"].exists()


@pytest.mark.parametrize(
    "text",
    [
        "root:*:19000:0:99999:7:::\n",  # shadow-style line
        "# comment\n" + GOOD,
        GOOD + "\n",  # blank line
        "agent1:plaintext\n",
        "",
    ],
)
def test_refuses_non_htpasswd_content(env, text):
    stage_file(env, text)
    r = run(env)
    assert r.returncode != 0, "content must be refused"
    assert not env["dest"].exists()


def test_refuses_group_writable_stage_dir(env):
    stage_file(env)
    env["stage"].chmod(0o775)
    r = run(env)
    assert r.returncode != 0 and "writable" in r.stderr
    assert not env["dest"].exists()


def test_refuses_group_writable_file(env):
    stage_file(env).chmod(0o660)
    r = run(env)
    assert r.returncode != 0 and "writable" in r.stderr


def test_refuses_stage_dir_owned_by_someone_else(env):
    stage_file(env)
    env["env"]["SUDO_UID"] = str(os.getuid() + 1)
    r = run(env)
    assert r.returncode != 0 and "not owned" in r.stderr


def test_refuses_arguments(env):
    stage_file(env)
    r = subprocess.run(
        ["bash", str(HELPER), "/etc/shadow"], env=env["env"], capture_output=True, text=True
    )
    assert r.returncode != 0 and "no arguments" in r.stderr


def chown_target(env):
    return (env["stage"].parent / "chown.log").read_text().strip()


def test_new_dest_gets_default_web_group(env):
    stage_file(env)
    assert run(env).returncode == 0
    assert chown_target(env) == "root:www-data"


def test_existing_root_group_is_not_inherited(env):
    # The old cp rule left DEST root:root; 0640 root:root would lock nginx out.
    env["dest"].write_text("old:x\n")
    env["env"]["FAKE_DEST_GROUP"] = "root"
    stage_file(env)
    assert run(env).returncode == 0
    assert chown_target(env) == "root:www-data"


def test_existing_non_root_group_is_kept(env):  # anti-vacuity for the test above
    env["dest"].write_text("old:x\n")
    env["env"]["FAKE_DEST_GROUP"] = "nginxgrp"
    stage_file(env)
    assert run(env).returncode == 0
    assert chown_target(env) == "root:nginxgrp"


def test_failed_chown_is_fatal_and_leaves_dest_untouched(env):
    # A missing web group must not silently yield root:root 0640 + success.
    env["dest"].write_text("old:x\n")
    env["env"]["FAKE_CHOWN_FAIL"] = "1"
    stage_file(env)
    r = run(env)
    assert r.returncode != 0 and "cannot chown" in r.stderr
    assert "installed" not in r.stdout
    assert env["dest"].read_text() == "old:x\n"
    assert [p.name for p in env["dest"].parent.iterdir()] == [env["dest"].name]


def test_existing_dest_replaced_atomically_without_leftovers(env):
    env["dest"].write_text("old:$apr1$x$y\n")
    stage_file(env)
    assert run(env).returncode == 0
    leftovers = [p for p in env["dest"].parent.iterdir() if p != env["dest"]]
    assert leftovers == []
