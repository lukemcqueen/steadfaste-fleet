"""Tests for fleet_doctor.checks._nginx_path_resolves (the SSL cert/key probe).

Why this exists (gisu finding 2026-12-01, verified on cisnet03): the doctor's
nginx check probed cert paths with Path.exists(), which swallows PermissionError
into False (pathlib catches OSError internally and returns False). A cert under
/etc/letsencrypt — a 0700 root-owned dir — therefore read as MISSING for a
non-root agent, and the `except PermissionError: return True` branch in the old
nested _path_ok never fired: the doctor FAILed valid certs while `certbot
certificates` and `sudo -n nginx -t` both passed. The fix distinguishes EACCES
(exists but unreadable -> present) from a genuine absence (missing -> FAIL),
which is exactly what Path.exists() cannot do.

The probe is a pure function of a path (no globals), so every branch is driven
here against tmp_path. The EACCES case uses a real chmod-000 directory so the
test is not vacuous: the old exists()-based probe returns False for it and this
test would fail against the pre-fix code.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))

from fleet_doctor.checks import _nginx_path_resolves  # noqa: E402


def test_genuinely_missing_path_is_false():
    """A path that does not exist must report absent (the FAIL case)."""
    assert _nginx_path_resolves("/nonexistent-ssl-cert-20261201/fullchain.pem") is False


def test_readable_file_is_true():
    """A normal readable file resolves (the PASS case)."""
    assert _nginx_path_resolves(str(REPO / "ops" / "install" / "cron-manifest.yaml")) is True


def test_eacces_parent_dir_counts_as_present(tmp_path):
    """A file under a 0700 dir exists but cannot be stat()ed by this user.

    This is the measured false-FAIL case (cisnet03 /etc/letsencrypt). The old
    exists()-based probe returned False here; the stat()-based probe raises
    PermissionError and reports present.
    """
    locked = tmp_path / "locked"
    locked.mkdir()
    secret = locked / "fullchain.pem"
    secret.write_text("x")
    try:
        locked.chmod(0o000)
        assert _nginx_path_resolves(str(secret)) is True
    finally:
        locked.chmod(0o700)  # restore so pytest can clean up tmp_path


def test_eacces_itself_is_reported_not_missing(tmp_path):
    """The EACCES branch must be distinguishable in the detail message.

    _path_info (used by the PASS detail) prints 'exists (root-owned, not
    readable by this user)' when the path is present-but-unreadable — that
    branch never fired while exists() swallowed the error.
    """
    from fleet_doctor.checks import _nginx_path_info

    locked = tmp_path / "locked2"
    locked.mkdir()
    (locked / "fullchain.pem").write_text("x")
    try:
        locked.chmod(0o000)
        info = _nginx_path_info(str(locked / "fullchain.pem"))
        assert "root-owned" in info, info
        assert "missing" not in info, info
    finally:
        locked.chmod(0o700)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
