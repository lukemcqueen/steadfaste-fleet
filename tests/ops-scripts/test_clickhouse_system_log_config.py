"""ClickHouse system-log retention contract for the Langfuse deploy config.

Why this exists (cisnet02, 2026-12): 02-low-memory.xml carried a
`<database_system><trace_log_ttl>7</trace_log_ttl>...` block. That is not a
ClickHouse setting; the server ignores unknown top-level elements silently, so
no system log ever expired. The memory profiler also kept writing stack traces
to system.trace_log with both query profilers off: 118 GiB in 38 days.

The checker below is run against the shipped files and against the old, broken
shape, so it is shown able to fail.
"""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

CONFIG_DIR = (
    Path(__file__).resolve().parents[2]
    / "ops" / "install" / "deploy" / "clickhouse-config.d"
)

# log table -> days kept
RETENTION_DAYS = {
    "text_log": 14,
    "metric_log": 7,
    "asynchronous_metric_log": 7,
    "query_log": 7,
    "query_thread_log": 7,
    "query_views_log": 7,
    "part_log": 7,
}

_TTL = re.compile(r"^event_date \+ INTERVAL (\d+) DAY DELETE$")


def _text(node, tag):
    child = node.find(tag)
    return (child.text or "").strip() if child is not None else None


def check_server_config(xml_text):
    """Return the list of retention problems in a config.d server file."""
    root = ET.fromstring(xml_text)
    problems = []

    if root.find("database_system") is not None:
        problems.append("<database_system> is not a ClickHouse setting: it expires nothing")
    for node in root.iter():
        if node.tag.endswith("_log_ttl"):
            problems.append(f"<{node.tag}> is not a ClickHouse setting")

    trace = root.find("trace_log")
    if trace is None or trace.get("remove") not in ("1", "remove"):
        problems.append('trace_log must be removed with <trace_log remove="1"/>')

    if _text(root, "total_memory_profiler_step") != "0":
        problems.append("total_memory_profiler_step must be 0")

    for name, days in RETENTION_DAYS.items():
        log = root.find(name)
        if log is None:
            problems.append(f"{name}: not configured, so it keeps the image default")
            continue
        if _text(log, "partition_by") != "event_date":
            problems.append(f"{name}: partition_by must be event_date (daily)")
        match = _TTL.match(_text(log, "ttl") or "")
        if not match:
            problems.append(f"{name}: no <ttl>event_date + INTERVAL N DAY DELETE</ttl>")
        elif int(match.group(1)) != days:
            problems.append(f"{name}: ttl is {match.group(1)} days, expected {days}")
        if log.find("engine") is not None:
            problems.append(f"{name}: <engine> cannot be combined with partition_by/ttl")
    return problems


def check_profile_config(xml_text):
    """Return the list of profiler problems in the users.d profile file."""
    profile = ET.fromstring(xml_text).find("profiles/default")
    if profile is None:
        return ["no <profiles><default> block"]
    return [
        f"{name} must be 0 in the default profile"
        for name in (
            "memory_profiler_step",
            "query_profiler_real_time_period_ns",
            "query_profiler_cpu_time_period_ns",
        )
        if _text(profile, name) != "0"
    ]


def test_shipped_config_expires_system_logs_and_disables_profilers():
    server = (CONFIG_DIR / "02-low-memory.xml").read_text(encoding="utf-8")
    profile = (CONFIG_DIR / "03-profile-defaults.xml").read_text(encoding="utf-8")
    assert check_server_config(server) == []
    assert check_profile_config(profile) == []


OLD_SERVER = """<clickhouse>
    <text_log><database>system</database><table>text_log</table>
        <partition_by>toYYYYMM(event_date)</partition_by></text_log>
    <metric_log><database>system</database><table>metric_log</table></metric_log>
    <query_log><database>system</database><table>query_log</table>
        <partition_by>event_date</partition_by>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl></query_log>
    <trace_log><database>system</database><table>trace_log</table></trace_log>
    <database_system>
        <trace_log_ttl>7</trace_log_ttl>
        <text_log_ttl>14</text_log_ttl>
    </database_system>
</clickhouse>"""

OLD_PROFILE = """<clickhouse><profiles><default>
    <query_profiler_real_time_period_ns>0</query_profiler_real_time_period_ns>
    <query_profiler_cpu_time_period_ns>0</query_profiler_cpu_time_period_ns>
</default></profiles></clickhouse>"""


def test_checker_rejects_the_old_config():
    problems = check_server_config(OLD_SERVER)
    joined = "\n".join(problems)
    assert "<database_system> is not a ClickHouse setting" in joined
    assert "<trace_log_ttl> is not a ClickHouse setting" in joined
    assert "trace_log must be removed" in joined
    assert "total_memory_profiler_step must be 0" in joined
    assert "text_log: partition_by must be event_date" in joined
    assert "metric_log: no <ttl>" in joined
    assert "query_log: ttl is 30 days, expected 7" in joined
    assert "part_log: not configured" in joined
    assert check_profile_config(OLD_PROFILE) == [
        "memory_profiler_step must be 0 in the default profile"
    ]
