"""Regression tests for deduplicating generated nginx deny directives."""
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops/install/deploy/nginx/fix-blocked-ips.py"


def load_script():
    spec = importlib.util.spec_from_file_location("fix_blocked_ips_dedup_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_generate_config_emits_each_valid_ip_once_in_first_seen_order(tmp_path, monkeypatch):
    module = load_script()
    repo = tmp_path / "repo"
    nginx = repo / "ops/install/deploy/nginx"
    nginx.mkdir(parents=True)
    ip_a = ".".join(("8", "8", "8", "8"))
    ip_b = ".".join(("1", "1", "1", "1"))
    (nginx / "blocked_ips.add").write_text(
        f"{ip_a}\n{ip_b}\n{ip_a}\n{ip_b}\n{ip_a}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "repo_dir", lambda _arg=None: str(repo))
    monkeypatch.setattr(module, "BLOCKED_CONF", str(tmp_path / "blocked_ips.conf"))
    monkeypatch.setattr(module, "ALLOW_MANUAL_CONF", str(tmp_path / "allow-ips-manual.conf"))

    lines, summary = module.generate_config()

    denies = [line for line in lines if line.startswith("deny ")]
    assert denies == [f"deny {ip_a};", f"deny {ip_b};"]
    assert "Generated: 2 blocked IPs" in summary
