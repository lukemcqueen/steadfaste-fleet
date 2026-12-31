"""Fleet's Codex compaction default must preserve native configuration layers."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops/scripts"))
from fleet_lib.codex_usage_defaults import LIMIT_KEY, SCOPE_KEY, apply_defaults
from fleet_lib.context_budget import COMPACT_AT_TOKENS as DEFAULT_LIMIT


class ConfigRpc:
    def __init__(self, config=None, layers=None, effective=None):
        self.config = {LIMIT_KEY: None, **(config or {})}
        self.layers = layers if layers is not None else [{"name": {"type": "user"}, "version": "v1"}]
        self.effective = effective if effective is not None else DEFAULT_LIMIT
        self.writes = []

    def request(self, method, args):
        if method == "config/read":
            config = {**self.config, LIMIT_KEY: self.effective} if self.writes else self.config
            return {"config": config, "layers": self.layers}
        assert method == "config/value/write"
        self.writes.append(args)
        return {"status": "ok"}


@pytest.mark.parametrize("config", [{LIMIT_KEY: 123_456}, {SCOPE_KEY: "body_after_prefix"}])
def test_explicit_setting_keeps_its_precedence(config):
    rpc = ConfigRpc(config)
    assert apply_defaults(rpc)[0]
    assert rpc.writes == []


def test_check_only_does_not_create_an_absent_limit():
    rpc = ConfigRpc()
    assert not apply_defaults(rpc, check=True)[0]
    assert rpc.writes == []


def test_write_requires_base_user_version_and_native_readback():
    rpc = ConfigRpc(effective=120_000)
    assert not apply_defaults(rpc)[0]
    assert rpc.writes == [{
        "keyPath": LIMIT_KEY, "value": DEFAULT_LIMIT, "mergeStrategy": "upsert", "expectedVersion": "v1",
    }]

    rpc = ConfigRpc(layers=[{"name": {"type": "user", "profile": "custom"}, "version": "v1"}])
    assert not apply_defaults(rpc)[0]
    assert rpc.writes == []


def test_unknown_native_setting_never_writes():
    rpc = ConfigRpc()
    rpc.config = {"model_auto_compact_token_limitt": None}
    assert not apply_defaults(rpc)[0]
    assert rpc.writes == []


@pytest.mark.parametrize("existing", ["", "model_auto_compact_token_limit = 180000\n"])
def test_real_codex_installer_isolated_and_idempotent(tmp_path, existing):
    if not shutil.which("codex"):
        pytest.skip("requires the Codex CLI")
    config = tmp_path / "config.toml"
    config.write_text(existing)
    installer = Path(__file__).resolve().parents[1] / "ops/scripts/install-codex-usage-defaults.sh"
    env = {**os.environ, "CODEX_HOME": str(tmp_path), "FLEET_CODEX_AUTO_COMPACT": "1"}
    cli = ["bash", str(installer)]
    for args in ([], [], ["--check"]):
        result = subprocess.run([*cli, *args], env=env, capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, (result.stdout, result.stderr)
    assert config.read_text().strip() == (existing.strip() or f"{LIMIT_KEY} = {DEFAULT_LIMIT}")
