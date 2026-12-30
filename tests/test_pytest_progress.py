"""The progress heartbeat is DEFAULT for every pytest run and speaks at least once a minute (ported from
steadfaste-s1-model; the plugin is tests/plugins/fleet_pytest_progress.py).

Negative controls (each was checked to fail when the thing it guards is broken - see check_* helpers and the
`*_can_fail` tests): the addopts line gone, the pythonpath line gone, an interval above 60 s, history trusted when it
covers <80% of the run, a child run that prints nothing."""
import configparser
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "tests" / "plugins"
sys.path.insert(0, str(PLUGINS))
import fleet_pytest_progress as pp  # noqa: E402


def check_config(text: str) -> list:
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(text)
    pt = cp["pytest"]
    fails = []
    if "-p fleet_pytest_progress" not in pt.get("addopts", ""):
        fails.append("addopts does not load fleet_pytest_progress")
    if "tests/plugins" not in pt.get("pythonpath", ""):
        fails.append("pythonpath does not make the plugin importable for a bare pytest")
    return fails


def test_plugin_is_loaded_by_default_in_pytest_ini():
    assert check_config((ROOT / "pytest.ini").read_text()) == []


def test_config_check_can_fail():
    assert check_config("[pytest]\naddopts = -v\npythonpath = tests/plugins\n")
    assert check_config("[pytest]\naddopts = -v -p fleet_pytest_progress\n")


def test_default_interval_is_at_most_a_minute():
    assert pp.INTERVAL <= 60
    assert pp.INTERVAL > 0


def test_estimate_uses_history_then_rate():
    secs, basis = pp.estimate_remaining(["a", "b", "c"], {"a": 10.0, "b": 20.0, "z": 30.0}, 5, 100)
    assert (secs, basis) == (10.0 + 20.0 + 20.0, "history")  # c unknown -> median 20
    secs, basis = pp.estimate_remaining(["a", "b"], {}, 4, 40)
    assert secs == 20.0 and "no history" in basis
    assert pp.estimate_remaining(["a"], {}, 0, 0)[0] is None


def test_history_covering_under_80_percent_is_ignored():
    # a history left by a partial run must NOT produce an ETA: 1 of 4 known -> rate basis
    secs, basis = pp.estimate_remaining(["c", "d"], {"a": 0.1}, 2, 20, all_ids=["a", "b", "c", "d"])
    assert secs == 20.0 and "rate" in basis
    # exactly 80% is trusted
    ids = ["a", "b", "c", "d", "e"]
    _, basis = pp.estimate_remaining(["e"], {i: 1.0 for i in ids[:4]}, 4, 4, all_ids=ids)
    assert basis == "history"


def test_resource_note_flags_a_saturated_host():
    assert pp.resource_note(15.9, 10, 200)[1] is False  # busy, but under the limit of 16 on 10 CPUs
    text, sat = pp.resource_note(3.0, 10, 200)
    assert not sat and "HOST SATURATED" not in text and "load 3.0/10cpu" in text
    text, sat = pp.resource_note(16.5, 10, 200)
    assert sat and "HOST SATURATED" in text
    assert pp.resource_note(0.0, 0, 0)[1] is False  # zero cpus must not divide by zero


def test_a_tick_carries_the_resource_numbers(tmp_path):
    (tmp_path / "test_r.py").write_text("def test_a():\n    pass\n")
    r = _run_child(tmp_path, ["test_r.py", "-p", "fleet_pytest_progress", "-o", f"pythonpath={PLUGINS}"])
    assert "cpu rss " in r.stderr, r.stderr
    state = json.loads((tmp_path / "status.json").read_text())
    assert "host_saturated" in state and "load " in state["resources"]


def test_status_file_is_written_even_when_the_tick_cannot_print(tmp_path, monkeypatch):
    class Dead:
        def write(self, *_):
            raise OSError("closed")
        flush = write
    monkeypatch.setattr(pp, "_OUT", Dead())
    plugin = pp.ProgressPlugin(tmp_path)
    plugin.status_file = tmp_path / "status.json"
    plugin.all_ids = ["a"]
    plugin._emit(note="x")
    assert json.loads((tmp_path / "status.json").read_text())["total"] == 1


def test_formatting():
    assert pp.fmt_duration(59) == "59s" and pp.fmt_duration(125) == "2m05s" and pp.fmt_duration(3700) == "1h01m"


def _child_env(tmp_path, interval):
    env = {k: v for k, v in os.environ.items() if k not in (pp.ACTIVE_ENV, "PYTHONPATH")}
    env.update(STEADFASTE_PROGRESS_INTERVAL=str(interval),
               STEADFASTE_PROGRESS_FILE=str(tmp_path / "status.json"),
               STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "durations.json"))
    return env


def _run_child(tmp_path, args, interval=1):
    return subprocess.run([sys.executable, "-m", "pytest", *args, "-q", "-p", "no:cacheprovider"],
                          cwd=tmp_path, env=_child_env(tmp_path, interval), capture_output=True, text=True, timeout=120)


def test_a_real_run_prints_progress_and_writes_status(tmp_path):
    """A child pytest with a 1s interval and a 3s test emits progress lines DURING the test and a final status file."""
    (tmp_path / "test_slowish.py").write_text("import time\ndef test_a():\n    time.sleep(3)\ndef test_b():\n    pass\n")
    r = _run_child(tmp_path, ["test_slowish.py", "-p", "fleet_pytest_progress", "-o", f"pythonpath={PLUGINS}"])
    assert r.returncode == 0, r.stdout + r.stderr
    ticks = [l for l in r.stderr.splitlines() if l.startswith("[progress ")]
    assert len(ticks) >= 3 and all("KST]" in t for t in ticks), r.stderr
    assert any("running test_slowish.py::test_a" in t for t in ticks), "no tick during the running test:\n" + r.stderr
    state = json.loads((tmp_path / "status.json").read_text())
    assert state["total"] == 2 and state["done"] == 2 and state["percent"] == 100.0 and state["note"] == "finished"
    assert set(json.loads((tmp_path / "durations.json").read_text())) == {"test_slowish.py::test_a", "test_slowish.py::test_b"}


def test_second_run_uses_history_for_the_eta(tmp_path):
    (tmp_path / "test_two.py").write_text("import time\ndef test_a():\n    time.sleep(2)\ndef test_b():\n    pass\n")
    args = ["test_two.py", "-p", "fleet_pytest_progress", "-o", f"pythonpath={PLUGINS}"]
    first = _run_child(tmp_path, args)
    assert "(history)" not in first.stderr and "no history" in first.stderr, first.stderr
    second = _run_child(tmp_path, args)
    assert "(history)" in second.stderr, second.stderr


def test_nested_run_stays_silent_and_leaves_the_outer_files_alone(tmp_path):
    (tmp_path / "test_n.py").write_text("def test_a():\n    pass\n")
    env = _child_env(tmp_path, 1)
    env[pp.ACTIVE_ENV] = "1"
    r = subprocess.run([sys.executable, "-m", "pytest", "test_n.py", "-q", "-p", "no:cacheprovider",
                        "-p", "fleet_pytest_progress", "-o", f"pythonpath={PLUGINS}"],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "[progress" not in r.stderr
    assert not (tmp_path / "status.json").exists() and not (tmp_path / "durations.json").exists()


def test_bare_pytest_in_the_repo_loads_the_plugin_without_pythonpath(tmp_path):
    """End to end on the real pytest.ini: collect-only prints the 'collected' tick, so the default wiring works."""
    r = subprocess.run([sys.executable, "-m", "pytest", "tests/test_pytest_progress.py", "--collect-only", "-q",
                        "-p", "no:cacheprovider"], cwd=ROOT, env=_child_env(tmp_path, 60),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[progress " in r.stderr and "collected" in r.stderr, r.stderr


def test_skill_template_matches_the_live_plugin():
    """skills/software-development/change-test-loop ships this plugin to other repos; they must not drift."""
    tpl = ROOT / "skills/software-development/change-test-loop/templates/fleet_pytest_progress.py"
    assert tpl.read_text() == (PLUGINS / "fleet_pytest_progress.py").read_text()


def test_malformed_env_values_fall_back_to_defaults(monkeypatch):
    """A bad STEADFASTE_PROGRESS_INTERVAL must not break the whole suite at import."""
    import importlib.util
    plugin = Path(__file__).resolve().parent / "plugins" / "fleet_pytest_progress.py"
    for bad in ("60s", "", "-5", "0"):
        monkeypatch.setenv("STEADFASTE_PROGRESS_INTERVAL", bad)
        monkeypatch.setenv("STEADFASTE_MAX_LOAD_FRACTION", "x")
        spec = importlib.util.spec_from_file_location("fpp_env_probe", plugin)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.INTERVAL == 60.0 and mod.MAX_LOAD_FRACTION == 1.6, bad


@pytest.mark.parametrize("payload", ["null", "[1, 2]", '{"a": "x"}', '"str"', "{not json"])
def test_odd_history_files_are_ignored_not_fatal(tmp_path, monkeypatch, payload):
    """Well-formed JSON that is not {test id: seconds} must not crash the collection hook."""
    import importlib.util, types
    plugin = Path(__file__).resolve().parent / "plugins" / "fleet_pytest_progress.py"
    hist = tmp_path / "h.json"
    hist.write_text(payload)
    monkeypatch.setenv("STEADFASTE_PROGRESS_HISTORY", str(hist))
    monkeypatch.setenv("STEADFASTE_PROGRESS_FILE", str(tmp_path / "s.json"))
    spec = importlib.util.spec_from_file_location("fpp_hist_probe", plugin)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    p = mod.ProgressPlugin(tmp_path)
    assert p.history_file == hist, "the test must read the payload it wrote"
    p._emit = lambda **k: None
    monkeypatch.setattr(mod.threading, "Thread", lambda **k: types.SimpleNamespace(start=lambda: None))
    p.pytest_collection_finish(types.SimpleNamespace(items=[types.SimpleNamespace(nodeid="t::a")]))
    assert p.history == {}


def _plugin_with_slow_writes(tmp_path, monkeypatch):
    """A plugin whose file writes take a moment and record how many of them overlap."""
    import threading
    import time
    monkeypatch.setenv("STEADFASTE_PROGRESS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setattr(pp, "_OUT", open(os.devnull, "w"))
    plugin = pp.ProgressPlugin(tmp_path)
    real, guard, seen = Path.write_text, threading.Lock(), {"now": 0, "most": 0}

    def slow(self, *args, **kwargs):
        with guard:
            seen["now"] += 1
            seen["most"] = max(seen["most"], seen["now"])
        time.sleep(0.05)
        try:
            return real(self, *args, **kwargs)
        finally:
            with guard:
                seen["now"] -= 1

    monkeypatch.setattr(Path, "write_text", slow)
    return plugin, seen


def test_two_threads_never_write_the_status_at_once(tmp_path, monkeypatch):
    """The ticker and the main thread share one temp file name (seen: 'Extra data: line 21' in status.json)."""
    import threading
    plugin, seen = _plugin_with_slow_writes(tmp_path, monkeypatch)
    threads = [threading.Thread(target=plugin._emit) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen["most"] == 1
    assert json.loads((tmp_path / "status.json").read_text())["total"] == 0


def test_a_tick_that_wakes_after_the_end_writes_nothing(tmp_path, monkeypatch):
    """The ticker has left its wait when the run finishes: 'finished' stays, and this run's own file stays gone."""
    import threading
    import types
    plugin, _ = _plugin_with_slow_writes(tmp_path, monkeypatch)
    woke, go = threading.Event(), threading.Event()

    def wait_once(_interval):
        if woke.is_set():
            return True
        woke.set()
        go.wait(10)
        return False

    flag = threading.Event()
    plugin.stop = types.SimpleNamespace(wait=wait_once, set=flag.set, is_set=flag.is_set)
    ticker = threading.Thread(target=plugin._loop)
    ticker.start()
    assert woke.wait(10)
    plugin.pytest_sessionfinish(None, 0)
    go.set()
    ticker.join(10)
    assert not ticker.is_alive()
    assert json.loads((tmp_path / "status.json").read_text())["note"] == "finished"
    assert not plugin.run_file.exists()
