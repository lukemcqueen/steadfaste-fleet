"""A message being handled right now is not a stuck message.

"Bus stuck msgs" failed on one look at the queue, so a message between the handler's read
and its archive made the doctor FAIL and could block a push (2026-12-31).
"""
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
sys.path.insert(0, str(REPO / "ops" / "scripts"))

from fleet_doctor import checks  # noqa: E402
from lib import fleet_bus  # noqa: E402


class Results:
    def __init__(self):
        self.rows = {}

    def add(self, name, status, detail="", fix=""):
        self.rows[name] = (status, detail)


@pytest.fixture
def run_check(monkeypatch):
    """Run the real bus check against a scripted queue; returns (status, seconds slept)."""
    def run(looks, latency=0):
        sent, slept, seen = {}, [], iter(looks)
        last = looks[-1]

        def send(queue, msg):
            sent.update(msg)
            return {"msg_id": "1"}

        def info(queue, deadline):
            assert sum(slept) < deadline
            slept.append(latency)
            result = next(seen, last)
            if isinstance(result, Exception):
                raise result
            return result

        fakes = {
            "bus_health": lambda *a, **k: {"status": "ok"},
            "bus_send": send,
            "bus_read": lambda *a, **k: {"msg_id": "1", "body": dict(sent)},
            "bus_archive": lambda *a, **k: True,
        }
        for name, fake in fakes.items():
            monkeypatch.setattr(fleet_bus, name, fake)
        monkeypatch.setattr(checks, "_bus_queue_info", info)
        monkeypatch.setattr(checks.time, "sleep", slept.append)
        monkeypatch.setattr(checks.time, "monotonic", lambda: sum(slept))
        res = Results()
        checks._check_bus_e2e(res)
        return res.rows["Bus stuck msgs"][0], sum(slept)
    return run


BUSY = {"depth": 0, "processing": 1}
IDLE = {"depth": 0, "processing": 0}


def test_a_message_in_flight_is_not_stuck(run_check):
    assert run_check([BUSY, BUSY, IDLE])[0] == "PASS"


def test_persistent_processing_counts_warn_after_the_settle_window(run_check):
    status, waited = run_check([BUSY])
    assert status == "WARN"
    assert waited == checks.STUCK_MSG_SETTLE_S


def test_continuous_turnover_does_not_block_a_push(run_check):
    # A different message can be active on every poll with no empty interval.
    polls = checks.STUCK_MSG_SETTLE_S // checks.STUCK_MSG_POLL_S
    looks = [dict(BUSY, processing=1 + i % 2) for i in range(polls)]
    assert run_check(looks) == ("WARN", checks.STUCK_MSG_SETTLE_S)


def test_slow_responses_count_against_the_same_deadline(run_check):
    assert run_check([BUSY, BUSY, IDLE], latency=8) == ("WARN", 20)


def test_late_queue_body_is_rejected(monkeypatch):
    elapsed = []
    monkeypatch.setattr(checks.time, "monotonic", lambda: sum(elapsed))
    monkeypatch.setattr(fleet_bus, "FLEET_BUS_TOKEN", "fixture")
    monkeypatch.setattr(fleet_bus, "BUS_URL", "http://localhost")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read1(self, size):
            elapsed.append(7)
            return b'{"processing": 0}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: Response())
    with pytest.raises(TimeoutError):
        checks._bus_queue_info("inbox", 20)
    assert elapsed == [7, 7, 7]


def test_authentication_retry_uses_remaining_time(monkeypatch):
    elapsed = []
    monkeypatch.setattr(checks.time, "monotonic", lambda: sum(elapsed))
    monkeypatch.setattr(fleet_bus, "FLEET_BUS_TOKEN", "fixture")
    monkeypatch.setattr(fleet_bus, "FLEET_BUS_AUTH", "fixture")
    monkeypatch.setattr(fleet_bus, "BUS_URL", "http://localhost")

    def rejected(request, timeout):
        elapsed.append(timeout)
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", rejected)
    with pytest.raises(urllib.error.HTTPError):
        checks._bus_queue_info("inbox", 10)
    assert elapsed == [8, 2]


def test_an_idle_queue_is_not_waited_for(run_check):
    assert run_check([IDLE]) == ("PASS", 0)


def test_pending_messages_still_warn(run_check):
    assert run_check([BUSY, {"depth": 2, "processing": 0}])[0] == "WARN"


def test_a_bus_that_stops_answering_is_not_a_pass(run_check):
    assert run_check([BUSY, OSError("down")])[0] == "SKIP"
