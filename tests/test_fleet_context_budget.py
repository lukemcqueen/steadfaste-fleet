"""Exercise the shared context policy against the native adapter contracts."""

from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops/scripts"))
from fleet_lib.context_budget import COMPACT_AT_TOKENS, set_opencode_compaction_default


@pytest.mark.parametrize(
    ("major", "existing", "expected"),
    [
        ("1", {}, {"auto": True}),
        ("2", {}, {"auto": True, "buffer": "20%"}),
        ("2", {"buffer": 40_000}, {"auto": True, "buffer": 40_000}),
        ("2", {"auto": False}, {"auto": False}),
    ],
)
def test_opencode_uses_native_relative_compaction_without_replacing_overrides(major, existing, expected):
    config = {"compaction": existing}
    set_opencode_compaction_default(config, major=major)
    assert config["compaction"] == expected


@pytest.mark.parametrize(("existing", "override", "expected"), [
    ("null", None, str(COMPACT_AT_TOKENS)),
    ("150000", None, "150000"),
    ("500000", None, str(COMPACT_AT_TOKENS)),
    ("150000", "190000", "190000"),
])
def test_hermes_native_cap_and_explicit_precedence(tmp_path, existing, override, expected):
    cli = tmp_path / "hermes"
    cli.write_text(
        '#!/bin/sh\n[ "$1" = config ] || exit 2\n'
        'case "$2:$3" in\n'
        'get:compression.threshold_tokens) [ "$4" = --json ] && cat "$CAP_FILE";;\n'
        'set:compression.threshold_tokens) printf "%s\\n" "$4" > "$CAP_FILE";;\n'
        '*) exit 2;;\nesac\n'
    )
    cli.chmod(0o755)
    config = tmp_path / "value"
    config.write_text(existing)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path), "PYTHON": sys.executable,
           "CAP_FILE": str(config)}
    if override is not None:
        env["SOFT_SESSION_CAP_TOKENS"] = override
    install = ROOT / "ops/scripts/install/install-soft-session-cap.sh"
    result = subprocess.run(["bash", str(install)], env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert config.read_text().strip() == expected


def test_hermes_aborts_if_the_per_host_context_override_cannot_be_read(tmp_path):
    cli = tmp_path / "hermes"
    cli.write_text('#!/bin/sh\ntouch "$HOME/config-accessed"\n')
    cli.chmod(0o755)
    awk = tmp_path / "awk"
    awk.write_text("#!/bin/sh\nexit 2\n")
    awk.chmod(0o755)
    override_file = tmp_path / "steadfaste-fleet" / ".env"
    override_file.parent.mkdir()
    override_file.write_text("SOFT_SESSION_CAP_TOKENS=150000\n")
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path), "PYTHON": sys.executable}
    install = ROOT / "ops/scripts/install/install-soft-session-cap.sh"
    result = subprocess.run(["bash", str(install)], env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 3 and "could not read" in result.stderr
    assert not (tmp_path / "config-accessed").exists()


@pytest.mark.parametrize("installer", [
    "install-codex-usage-defaults.sh", "install/install-soft-session-cap.sh",
])
def test_uninstall_leaves_native_settings_alone(installer, tmp_path):
    install = ROOT / "ops/scripts" / installer
    codex_home = tmp_path / ".codex"
    hermes_home = tmp_path / ".hermes"
    settings = {
        codex_home / "config.toml": b"model_auto_compact_token_limit = 150000\n",
        hermes_home / "config.yaml": b"compression:\n  threshold_tokens: 170000\n",
    }
    for path, contents in settings.items():
        path.parent.mkdir()
        path.write_bytes(contents)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "CODEX_HOME": str(codex_home), "HERMES_HOME": str(hermes_home),
           "XDG_CONFIG_HOME": str(tmp_path / ".config")}
    result = subprocess.run(["bash", str(install), "--remove"], cwd=tmp_path,
                            env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0
    assert "retained native compaction settings" in result.stdout
    assert {path: path.read_bytes() for path in settings} == settings
