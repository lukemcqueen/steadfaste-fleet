"""orch-bus-audit-watchdog.py: one run ends, and an alert is raised once.

It used to call main() from inside main() (every run recursed until Python gave
up), and it never saved its state (every run would alert again).
"""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"
WATCHDOG = SCRIPTS / "orch-bus" / "orch-bus-audit-watchdog.py"


@pytest.fixture
def watchdog(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("orch_bus_audit_watchdog", WATCHDOG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stub_bus(module, dlq_pending):
    def psql(query):
        if "_dlq" in query and "GROUP BY" in query:
            return f" inbox_esther_dlq | {dlq_pending}\n" if dlq_pending else ""
        return ""
    module.run_psql = psql


def test_a_run_ends_and_a_dlq_alert_is_raised_once(watchdog, capsys):
    stub_bus(watchdog, 9)
    watchdog.main()
    first = capsys.readouterr().out
    assert first.count("DLQ growing: inbox_esther_dlq") == 1
    watchdog.main()
    assert "DLQ growing" not in capsys.readouterr().out      # already alerted


def test_main_is_not_called_from_inside_itself():
    import ast
    tree = ast.parse(WATCHDOG.read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    own_calls = [c for c in ast.walk(main)
                 if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "main"]
    assert not own_calls
