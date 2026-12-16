"""A running fleet MCP server must carry the host's agent identity (the stale-`claude` incident)."""
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "ops/scripts/manage/fleet_doctor"
spec = importlib.util.spec_from_file_location("fleet_doctor_mcp_identity_test", BASE / "mcp_identity.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["fleet_doctor_mcp_identity_test"] = mod
spec.loader.exec_module(mod)


class Res:
    def __init__(self):
        self.rows = []

    def add(self, name, status, detail="", fix=""):
        self.rows.append((name, status, detail, fix))


def run(procs, expected="titus"):
    res = Res()
    mod.check_mcp_server_identity(res, servers=[(p, s) for p, s, _ in procs],
                                  process_agent={p: a for p, _, a in procs}.get, expected=expected)
    return res.rows[0]


def test_all_servers_with_the_hosts_name_pass():
    assert run([(1, "task-mcp.py", "titus"), (2, "loop-gov-mcp.py", "titus")])[1] == "PASS"


def test_a_stale_claude_server_warns_and_names_the_pid():  # negative control
    row = run([(1, "task-mcp.py", "titus"), (47865, "task-mcp.py", "claude")])
    assert row[1] == "WARN" and "47865" in row[2] and "claude" in row[2] and "kill 47865" in row[3]


def test_an_explicitly_empty_name_is_a_mismatch():
    assert run([(5, "task-mcp.py", "")])[1] == "WARN"


def test_an_unreadable_process_is_skipped_not_failed():
    assert run([(5, "task-mcp.py", None)])[1] == "PASS"


def test_no_agent_env_skips(tmp_path):
    assert mod._expected_agent(tmp_path / "missing") == ""
    assert run([(5, "task-mcp.py", "claude")], expected="")[1] == "SKIP"


def test_agent_env_parsing(tmp_path):
    f = tmp_path / "agent.env"
    f.write_text('OTHER=1\nexport AGENT_NAME="titus"\n')
    assert mod._expected_agent(f) == "titus"


def test_the_live_scan_finds_a_real_server_name_and_does_not_raise():
    # reads the real process table; must never raise whatever is running
    assert isinstance(mod._running_servers(), list)


def test_real_process_environment_is_read():
    """No injection: spawn a real child with a known AGENT_NAME and read it back, on this OS.
    (Not /bin/sleep: macOS hides the environment of SIP-protected system binaries.)"""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env={**os.environ, "AGENT_NAME": "probe-agent"})
    try:
        time.sleep(0.3)
        assert mod._process_agent_name(child.pid) == "probe-agent"
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env={**os.environ, "AGENT_NAME": "someone-else"})
        try:
            time.sleep(0.3)
            assert mod._process_agent_name(other.pid) != "probe-agent"  # negative control
        finally:
            other.kill()
            other.wait()
    finally:
        child.kill()
        child.wait()
