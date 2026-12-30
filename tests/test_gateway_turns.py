"""Turns that can be stopped, show progress and know what was replied to.

Agents are stand-in Python scripts, so no model is called.
"""
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts"))

from fleet_gateway import agents as A          # noqa: E402
from fleet_gateway import daemon as D          # noqa: E402
from fleet_gateway import transport as T       # noqa: E402

CHAT = 900001


class Tr:
    channel = "telegram"

    def __init__(self):
        self.offset = 0
        self.sent, self.texts, self.edits = [], [], []

    def get_updates(self, timeout=30):
        return []

    def parse(self, raw):
        return dict(raw)

    def send(self, envelope):
        self.sent.append(envelope["body"])
        return True

    def send_text(self, chat_id, text, thread_id=None):
        self.texts.append(text)
        return 70 + len(self.texts)

    def edit_message(self, chat_id, message_id, text, buttons=None, parse_mode=""):
        self.edits.append(text)
        return True


def msg(body, **extra):
    return {"msg_id": str(uuid.uuid4()), "ts": 1, "from_agent": "", "to_agent": "x",
            "channel": "telegram", "channel_user_id": CHAT, "thread_id": None,
            "body": body, "media": [], "reply_to_msg_id": None, "ack_required": False,
            "tg_kind": "message", **extra}


def agent(tmp_path, code, **spec):
    script = tmp_path / "agent.py"
    script.write_text(code)
    return A.CommandBackend(A.AgentSpec.from_dict(
        {"name": "x", "kind": "command", "command": [sys.executable, str(script)], **spec}))


def gateway(backend):
    tr = Tr()
    return D.Gateway(transport=tr, backends={"x": backend}, default_agent="x",
                     allowed_users=None, concurrent_turns=True), tr


def until(check, seconds=15):
    end = time.time() + seconds
    while not check():
        assert time.time() < end, "timed out waiting"
        time.sleep(0.05)


# The agent starts a child that writes to a file for as long as it lives; /stop must kill it.
SLOW = """
import subprocess, sys, time
from pathlib import Path
here = Path(__file__).parent
if sys.argv[-1] == "slow":
    subprocess.Popen([sys.executable, "-c",
        "import time,sys\\nfor _ in range(1200):\\n open(sys.argv[1],'a').write('x'); time.sleep(0.05)", str(here / "late")])
    while not (here / "late").exists():
        time.sleep(0.02)
    (here / "started").write_text("x")
    time.sleep(60)
print("answer to " + sys.argv[-1])
"""


def child_is_dead(tmp_path):
    """The child writes every 50 ms while it lives: a file that stays the same for 0.6 s has no writer."""
    size = (tmp_path / "late").stat().st_size
    assert size > 0, "the child never ran, so its death proves nothing"
    time.sleep(0.6)
    return (tmp_path / "late").stat().st_size == size


def test_known_bad_a_child_that_is_still_alive_is_seen(tmp_path):
    child = subprocess.Popen([sys.executable, "-c",
        "import time,sys\nwhile True:\n open(sys.argv[1],'a').write('x'); time.sleep(0.05)", str(tmp_path / "late")])
    try:
        until(lambda: (tmp_path / "late").exists() and (tmp_path / "late").stat().st_size)
        assert not child_is_dead(tmp_path)
    finally:
        child.kill()
        child.wait()
    assert child_is_dead(tmp_path)


@pytest.mark.parametrize("stream", [False, True])
def test_stop_ends_the_turn_and_its_children(tmp_path, stream):
    gw, tr = gateway(agent(tmp_path, SLOW, stream=stream))
    gw._turn(msg("slow"))                      # returns while the agent still runs
    until(lambda: (tmp_path / "started").exists())
    gw._turn(msg("next"))                      # queued behind the running turn
    gw._turn(msg("/stop"))
    until(lambda: not gw.inflight)
    assert child_is_dead(tmp_path), "the agent's child outlived /stop"
    assert any("Stopped" in s and "1 queued" in s for s in tr.sent), tr.sent
    assert not any("answer to" in s or "could not answer" in s for s in tr.sent), tr.sent
    gw._turn(msg("again"))                     # the chat is usable afterwards
    until(lambda: any(s == "answer to again" for s in tr.sent + tr.texts + tr.edits))


# Claude Code and others start shells in a NEW process group.
DETACHED = SLOW.replace('str(here / "late")])', 'str(here / "late")], start_new_session=True)')


def test_stop_reaches_a_child_that_left_the_group(tmp_path):
    assert "start_new_session" in DETACHED
    gw, tr = gateway(agent(tmp_path, DETACHED))
    gw._turn(msg("slow"))
    until(lambda: (tmp_path / "started").exists())
    gw._turn(msg("/stop"))
    until(lambda: not gw.inflight)
    assert child_is_dead(tmp_path)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux /proc only")
def test_stop_reaches_that_child_without_ps(tmp_path, monkeypatch):
    """Minimal Linux images have no `ps`."""
    monkeypatch.setenv("PATH", str(tmp_path))
    test_stop_reaches_a_child_that_left_the_group(tmp_path)


def test_the_proc_table_is_read_past_odd_process_names(tmp_path):
    for pid, name, parent in ((10, "agent", 1), (11, "sh (x) y", 10), (12, "sleep", 11)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 10 10 0\n")
    (tmp_path / "99").mkdir()  # exited while being read: no stat file
    (tmp_path / "meminfo").write_text("x")
    assert sorted(A._proc_table(str(tmp_path))) == [(10, 1), (11, 10), (12, 11)]


def test_stop_with_nothing_running_says_so(tmp_path):
    gw, tr = gateway(agent(tmp_path, SLOW))
    gw._turn(msg("/stop"))
    assert tr.sent == ["Nothing is running."]


def test_a_queued_message_runs_after_the_turn(tmp_path):
    gw, tr = gateway(agent(tmp_path, "import sys,time; time.sleep(0.3); print(sys.argv[-1])"))
    gw._turn(msg("one"))
    gw._turn(msg("two"))
    until(lambda: tr.sent == ["one", "two"])
    until(lambda: not gw.inflight)


def test_compact_waits_for_the_turn_and_can_be_stopped(tmp_path):
    backend = agent(tmp_path, SLOW, commands={"compact": {
        "argv": [sys.executable, "-c", "import time; time.sleep(60)"], "timeout_s": 90}})
    gw, tr = gateway(backend)
    gw._turn(msg("slow"))
    gw._turn(msg("/compact"))
    assert "/stop" in tr.sent[-1]              # refused while a turn runs
    gw._turn(msg("/stop"))
    until(lambda: not gw.inflight)
    gw._turn(msg("/compact"))
    until(lambda: CHAT in gw.inflight)
    started = time.time()
    gw._turn(msg("/stop"))
    until(lambda: not gw.inflight)
    assert time.time() - started < 15
    assert not any("could not run" in s for s in tr.sent), tr.sent


def test_stop_all_ends_every_running_turn(tmp_path):
    gw, tr = gateway(agent(tmp_path, SLOW))
    gw._turn(msg("slow"))
    until(lambda: (tmp_path / "started").exists())
    gw.stop_all()
    until(lambda: not gw.inflight)
    assert child_is_dead(tmp_path)


STEPS = """
import sys, time
for step in ("read a.py", "run tests"):
    print("tool: " + step, file=sys.stderr, flush=True); time.sleep(0.4)
print("all done")
"""


def test_progress_is_one_message_and_the_answer_is_a_new_one(tmp_path, monkeypatch):
    monkeypatch.setattr(D._Streamer, "MIN_INTERVAL_S", 0.2)
    gw, tr = gateway(agent(tmp_path, STEPS, stream=True, stream_stderr=True))
    gw._turn(msg("go"))
    until(lambda: "all done" in tr.sent)
    until(lambda: not gw.inflight)
    assert len(tr.texts) == 1, tr.texts
    shown = "\n".join(tr.texts + tr.edits)
    assert "Working" in shown and "• tool: read a.py\n• tool: run tests" in shown, shown
    assert tr.edits[-1].startswith("✅ Done"), tr.edits[-1]


def test_a_quiet_agent_still_shows_it_is_working(tmp_path):
    go = tmp_path / "go"
    gw, tr = gateway(agent(tmp_path, f"import os,time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)\nprint('hi')"))
    gw.HEARTBEAT_AFTER_S = 0.2
    gw._turn(msg("go"))
    until(lambda: gw._refresh_typing() or tr.texts)         # the agent answers only after the sign was seen
    go.touch()
    until(lambda: "hi" in tr.sent)
    assert tr.texts and "Working" in tr.texts[0], tr.texts


def test_a_quick_answer_gets_no_progress_message(tmp_path):
    gw, tr = gateway(agent(tmp_path, "print('hi')"))
    gw._turn(msg("go"))
    until(lambda: tr.sent == ["hi"])
    gw._refresh_typing()
    assert not tr.texts


def test_the_failure_reason_reaches_the_chat(tmp_path):
    code = "import sys; print('model_resolution_failed', file=sys.stderr); sys.exit(3)"
    for stream in (False, True):
        gw, tr = gateway(agent(tmp_path, code, stream=stream, stream_stderr=stream))
        gw._turn(msg("go"))
        until(lambda: tr.sent)
        assert "model_resolution_failed" in tr.sent[-1], tr.sent


def parse(message):
    tr = T.TelegramAdapter.__new__(T.TelegramAdapter)
    return tr.parse({"update_id": 1, "message": {
        "message_id": 5, "date": 1, "chat": {"id": CHAT}, "text": "and this?", **message}})


def test_a_reply_carries_what_was_replied_to(tmp_path):
    got = parse({"reply_to_message": {"message_id": 4, "text": "the plan is B\nstep 2",
                                      "from": {"is_bot": True}}})
    prompt = agent(tmp_path, "")._prompt(got | {"to_agent": "x"})
    assert "replying to your earlier message" in prompt
    assert "> the plan is B\n> step 2" in prompt
    assert prompt.endswith("\n\nand this?")


def test_a_selected_quote_wins_over_the_whole_message(tmp_path):
    got = parse({"reply_to_message": {"message_id": 4, "text": "all of it", "from": {}},
                 "quote": {"text": "just this"}})
    assert got["reply_to_text"] == "just this" and got["reply_to_bot"] is False


def test_nothing_is_quoted_for_topic_starters_or_commands(tmp_path):
    topic = parse({"reply_to_message": {"message_id": 1, "forum_topic_created": {}}})
    assert not topic.get("reply_to_text")
    cmd = parse({"text": "/review", "reply_to_message": {"message_id": 4, "text": "t"}})
    assert agent(tmp_path, "")._prompt(cmd | {"to_agent": "x"}) == "/review"
