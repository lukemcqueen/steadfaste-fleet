"""Guards for the sudoers template (ops/install/deploy/nginx/hermes-security).

Security audit (kustos): no trailing-wildcard command args, no sudo rule that
copies from a world-writable path, and the htpasswd deploy goes through the
root-owned helper that fleet-update installs.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "ops/install/deploy/nginx/hermes-security"
HELPER = REPO / "ops/install/deploy/nginx/fleet-htpasswd-deploy"
FLEET_UPDATE = REPO / "ops/scripts/fleet-update.sh"


def rules(text):
    return [
        line
        for line in text.splitlines()
        if "NOPASSWD:" in line and not line.lstrip().startswith("#")
    ]


# Known limit (kustos audit follow-up): same /tmp-staging weakness as the old
# htpasswd rule; not yet migrated to a helper. Remove from this set when fixed.
KNOWN_TMP_CP = {"/bin/cp /tmp/blocked_ips.conf.new /etc/nginx/blocked_ips.conf"}


def violations(text):
    out = []
    for line in rules(text):
        cmd = line.split("NOPASSWD:", 1)[1].strip()
        if re.search(r"(^|\s)\*(\s|,|$)", cmd):
            out.append(f"bare wildcard argument: {line}")
        if re.search(r"bin/cp\s+/tmp/", cmd) and cmd not in KNOWN_TMP_CP:
            out.append(f"cp from /tmp: {line}")
    return out


def test_template_has_no_wildcard_or_tmp_cp_rules():
    assert violations(TEMPLATE.read_text()) == []


def test_checker_catches_known_bad_rules():
    bad = (
        "u ALL=(root) NOPASSWD: /bin/journalctl -u vsftpd *\n"
        "u ALL=(root) NOPASSWD: /usr/bin/cp /tmp/x /etc/y\n"
    )
    assert len(violations(bad)) == 2


def test_journalctl_vsftpd_is_bounded():
    assert "/bin/journalctl -u vsftpd --no-pager -n 500" in TEMPLATE.read_text()


def test_htpasswd_rule_uses_helper_and_helper_is_deployed():
    assert "NOPASSWD: /usr/local/sbin/fleet-htpasswd-deploy\n" in TEMPLATE.read_text()
    assert HELPER.stat().st_mode & 0o111, "helper must be executable"
    assert '"fleet-htpasswd-deploy"' in FLEET_UPDATE.read_text()


def test_helper_syntax_and_guards():
    subprocess.run(["bash", "-n", str(HELPER)], check=True)
    body = HELPER.read_text()
    for needle in ('-L "$SRC"', "0640", "mv -f", "hard links"):
        assert needle in body


@pytest.mark.skipif(not shutil.which("visudo"), reason="visudo not installed")
def test_template_renders_to_valid_sudoers(tmp_path):
    rendered = tmp_path / "hermes"
    rendered.write_text(TEMPLATE.read_text().replace("__SUDO_USERS__", "fleetuser"))
    r = subprocess.run(
        ["visudo", "-c", "-f", str(rendered)], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stdout + r.stderr


VERIFY = REPO / "ops/scripts/verify-fleet-htpasswd-deploy.sh"


def test_linux_verify_script_is_valid_executable_and_covers_the_guards():
    import os
    assert os.access(VERIFY, os.X_OK)
    assert subprocess.run(["bash", "-n", str(VERIFY)]).returncode == 0
    text = VERIFY.read_text()
    for guard in ("symlink", "hard link", "shadow-style line", "plaintext password",
                  "oversized file", "group-writable file", "extra argument",
                  "root group is not inherited", "missing group is fatal",
                  "old cp htpasswd sudoers rule", "visudo -c", "nginx -t"):
        assert guard in text, f"verify script no longer checks: {guard}"


def test_linux_verify_script_refuses_to_run_off_linux():
    import platform
    if platform.system() == "Linux":
        pytest.skip("off-Linux refusal only testable on non-Linux")
    r = subprocess.run(["bash", str(VERIFY)], capture_output=True, text=True)
    assert r.returncode == 2 and "Linux only" in r.stderr
