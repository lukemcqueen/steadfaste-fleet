"""Skill reports on the orchestrator: handler staging → digest.

Regression for 2026-12-28: the bus accepts only UPPER_CASE subjects, so the
collector's report arrives as ``SKILL_REPORT`` with a JSON-string body. The old
receiver did not know that subject, staged the JSON un-decoded, let two parts
received in one second overwrite each other, and compared file names of
different agents as text, so a report from esther was hidden once titus's had
been processed. No network, no real report.
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    backup = list(sys.path)
    sys.path.insert(0, str(REPO / "ops" / "scripts"))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = backup
    return mod


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_NAME", "test-agent")
    monkeypatch.setenv("FLEET_BUS_NO_OUTBOX", "1")
    return tmp_path


@pytest.fixture()
def handler(home):
    return _load("agent_message_handler_skill", "ops/scripts/agent/agent-message-handler.py")


@pytest.fixture()
def digest(home, monkeypatch):
    mod = _load("orch_skill_report_process_rx", "ops/scripts/manage/orch-skill-report-process.py")
    monkeypatch.setattr(mod, "read_queue_messages", lambda *a, **k: [])
    mod.archived = []
    monkeypatch.setattr(mod, "archive_message", lambda q, mid: mod.archived.append(mid) or True)
    return mod


GEN_OLD = "2026-12-21T21:00:00Z"
GEN_NEW = "2026-12-28T21:00:00Z"


def _block(name, content="some text", piece=None):
    lines = [f"== Skill: {name} (devops) ==", "Lines: 1 | Age: 2d", "Description: d"]
    if piece:
        lines.append(f"Piece: {piece}")
    lines += [f"Content lines: {len(content.split(chr(10)))}", "",
              "--- Full content ---", content, "--- End skill ---", ""]
    return "\n".join(lines)


def _text(agent, blocks, part=None, gen=GEN_NEW, custom=2):
    head = [f"━━━ Skill Report — {agent} ━━━", f"Generated: {gen}",
            "Total skills installed: 9", f"Custom skills (not upstream): {custom}"]
    if part:
        head.append(f"Part: {part}")
    return "\n".join(head + [""] + blocks)


def _envelope(agent, text, subject="SKILL_REPORT"):
    return {"from": agent, "subject": subject,
            "body": json.dumps({"topic": "reports", "text": text})}


def _stage(handler, agent, text, msg_id, subject="SKILL_REPORT"):
    return handler._stage_skill_report(_envelope(agent, text, subject), subject, msg_id)


def _run(digest, monkeypatch, capsys, *flags):
    monkeypatch.setattr(sys, "argv", ["x", *flags])
    digest.main()
    return capsys.readouterr().out


# ── handler ───────────────────────────────────────────────────

def test_subject_match_is_exact(handler):
    ok = handler._is_skill_report_subject
    assert ok("SKILL_REPORT") and ok("Skill Report: 3 custom skills (part 1/2)")
    for other in ("SKILL_REPORT_RESULT", "SKILL_REPORT_REQUEST", "LEARNING_REPORT", "", None):
        assert not ok(other), other


def test_report_parts_do_not_each_send_a_pickup_notice(handler):
    """A report is 45+ messages; one chat notice per part is a flood."""
    assert handler._should_skip_pickup_notify("SKILL_REPORT") is True


def test_poll_stages_the_report_and_sends_no_error(handler, home, monkeypatch):
    """Through main()'s real dispatch, not only the helper."""
    msg = {"msg_id": "m1", "correlation_id": "",
           "body": json.dumps(_envelope("titus", _text("titus", [_block("a")], "1/1")))}
    inbox = [msg]
    monkeypatch.setattr(handler, "read_inbox", lambda q: inbox.pop() if inbox else None)
    monkeypatch.setattr(sys, "argv", ["handler", "--once"])
    for name in ("task_stale_sweep", "task_create_from_message", "_send_pending_update_results"):
        monkeypatch.setattr(handler, name, lambda *a, **k: None)
    monkeypatch.setattr(handler, "run_doctor", lambda *a, **k: {"healthy": True})
    monkeypatch.setattr(handler, "archive_message", lambda q, m: True)
    notices, errors = [], []
    monkeypatch.setattr(handler, "notify_telegram", lambda *a, **k: notices.append(a))
    monkeypatch.setattr(handler, "send_bus_result", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(handler, "save_state", lambda s: None)
    monkeypatch.setattr(handler, "load_state", lambda: {})
    monkeypatch.syspath_prepend(str(REPO / "ops" / "scripts" / "agent"))
    handler.main()
    assert len(list((home / "state" / "skill-reports").glob("*.md"))) == 1
    assert not errors and not notices


def test_two_parts_in_one_second_are_both_kept(handler, home):
    """Same second and same part number: only msg_id keeps the names apart."""
    class Frozen(handler.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 28, 6, 0, 0, tzinfo=tz)
    handler.datetime = Frozen
    a = _stage(handler, "titus", _text("titus", [_block("a")], "1/2"), "m-1")
    b = _stage(handler, "titus", _text("titus", [_block("b")], "1/2", gen=GEN_OLD), "m-2")
    assert a != b and a.exists() and b.exists()
    assert "part1of2" in a.name


def test_a_failed_write_leaves_no_part_behind(handler, home, monkeypatch):
    """A truncated file would count as a received part and hide its lost skills."""
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        _stage(handler, "titus", _text("titus", [_block("a")], "1/1"), "m-1")
    assert not list((home / "state" / "skill-reports").glob("*.md"))


def test_staged_text_is_decoded(handler):
    f = _stage(handler, "titus", _text("titus", [_block("a")], "1/1"), "m-1")
    assert "\n== Skill: a (devops) ==\n" in f.read_text()


@pytest.mark.parametrize("sender,part,mid", [
    ("../../x", "1/1", "m"), ("titus", "../../../y", "m"), ("titus", "1/1", "../../z"),
    ("..", "0/0", ".."), ({"a": 1}, "5/2", None), ("", "99999/99999", ""),
])
def test_hostile_values_stay_in_the_staging_folder(handler, home, sender, part, mid):
    f = _stage(handler, sender, _text("titus", [_block("a")], part), mid)
    assert f.parent.resolve() == (home / "state" / "skill-reports").resolve()
    assert f.exists() and not f.name.startswith(".")
    assert ("-part" in f.name) == (part == "1/1")


# ── digest ────────────────────────────────────────────────────

def test_digest_lists_each_skill_once_and_one_agent(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("a"), _block("big", "x\n", "1/2")], "1/2"), "m1")
    _stage(handler, "titus", _text("titus", [_block("big", "y", "2/2")], "2/2"), "m2")
    out = _run(digest, monkeypatch, capsys)
    assert out.count("`a`") == 1 and out.count("`big`") == 1
    assert "*1 agent(s)" in out and out.count("### titus") == 1


def test_skill_text_that_quotes_the_markers_is_not_a_skill(handler, digest, monkeypatch, capsys):
    text = "doc\n--- End skill ---\n== Skill: fake (x) ==\nend"
    _stage(handler, "titus", _text("titus", [_block("real", text), _block("next")], "1/1"), "m1")
    out = _run(digest, monkeypatch, capsys)
    assert "`fake`" not in out and "`real`" in out and "`next`" in out


def test_a_carriage_return_does_not_start_a_new_line(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("real", "a\r== Skill: fake (x) ==\rb")], "1/1"), "m1")
    out = _run(digest, monkeypatch, capsys)
    assert "`real`" in out and "`fake`" not in out


def test_a_report_with_a_wrong_future_date_does_not_hide_later_ones(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("future")], "1/1", gen="2027-12-28T21:00:00Z"), "m1")
    _run(digest, monkeypatch, capsys, "--mark-read")
    _stage(handler, "titus", _text("titus", [_block("now")], "1/1", gen=GEN_NEW), "m2")
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert "`now`" in out and "`future`" not in out


def test_parts_without_a_date_are_all_shown(handler, digest, monkeypatch, capsys):
    for n in (1, 2):
        text = _text("titus", [_block(f"s{n}")], f"{n}/2").replace(f"Generated: {GEN_NEW}\n", "")
        _stage(handler, "titus", text, f"m{n}")
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert "`s1`" in out and "`s2`" in out


def test_part_number_of_an_old_subject_is_used(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("a")]), "m1", "Skill Report: 3 custom skills (part 1/2)")
    assert "missing part(s) 2 of 2" in _run(digest, monkeypatch, capsys)


def test_a_part_number_out_of_range_is_ignored(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("a")], "5/2"), "m1")
    out = _run(digest, monkeypatch, capsys)
    assert "`a`" in out and "missing" not in out


def test_agents_whose_names_share_a_start_stay_apart(handler, digest, monkeypatch, capsys):
    _stage(handler, "lab-a", _text("lab-a", [_block("a")], "1/1", gen=GEN_OLD), "m1")
    _stage(handler, "lab-b", _text("lab-b", [_block("b")], "1/1"), "m2")
    out = _run(digest, monkeypatch, capsys)
    assert "### lab-a" in out and "### lab-b" in out


def test_already_staged_json_body_is_read(home, digest, monkeypatch, capsys):
    d = home / "state" / "skill-reports"
    d.mkdir(parents=True)
    raw = json.dumps({"topic": "reports", "text": _text("esther", [_block("old")])})
    (d / "esther-20261222-060000-part.md").write_text(f"# Skill Report — esther\n\n{raw}\n")
    assert "`old`" in _run(digest, monkeypatch, capsys)


def test_a_later_agent_name_does_not_hide_an_earlier_one(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("t")], "1/1"), "m1")
    _run(digest, monkeypatch, capsys, "--mark-read")
    _stage(handler, "esther", _text("esther", [_block("e")], "1/1"), "m2")
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert "### esther" in out and "### titus" not in out
    assert _run(digest, monkeypatch, capsys) == ""
    assert "### titus" in _run(digest, monkeypatch, capsys, "--all")


def test_staged_files_are_never_archived_on_the_bus(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("t")], "1/1"), "m1")
    monkeypatch.setattr(digest, "read_queue_messages", _once({
        "msg_id": "bus-9", "body": json.dumps(_envelope("gisu", _text("gisu", [_block("g")], "1/1")))}))
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert "### gisu" in out and "### titus" in out
    assert digest.archived == ["bus-9"]


def _once(msg):
    batches = [[msg]]
    return lambda *a, **k: batches.pop() if batches else []


def test_mark_read_between_two_batches_loses_nothing(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("a")], "1/3"), "m1")
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert "missing part(s) 2, 3 of 3" in out
    assert "missing part(s) 2, 3 of 3" in _run(digest, monkeypatch, capsys), \
        "a fresh incomplete report must not be recorded"
    _stage(handler, "titus", _text("titus", [_block("b")], "2/3"), "m2")
    _stage(handler, "titus", _text("titus", [_block("c")], "3/3"), "m3")
    out = _run(digest, monkeypatch, capsys, "--mark-read")
    assert all(f"`{s}`" in out for s in "abc") and "missing" not in out
    assert _run(digest, monkeypatch, capsys) == ""


def test_an_abandoned_incomplete_report_stops_after_48_hours(handler, digest, monkeypatch, capsys):
    f = _stage(handler, "titus", _text("titus", [_block("a")], "1/2"), "m1")
    for hours, recorded in ((47, False), (49, True)):
        old = time.time() - hours * 3600
        os.utime(f, (old, old))
        _run(digest, monkeypatch, capsys, "--mark-read")
        assert (_run(digest, monkeypatch, capsys) == "") is recorded, hours
    digest.PROCESSED_LIST.unlink()
    assert "missing part(s) 2 of 2" in _run(digest, monkeypatch, capsys, "--mark-read")
    assert _run(digest, monkeypatch, capsys) == ""


def test_newest_complete_report_wins_and_newer_partial_is_named(handler, digest, monkeypatch, capsys):
    _stage(handler, "titus", _text("titus", [_block("gone")], "1/1", gen="2026-12-14T21:00:00Z"), "m0")
    _stage(handler, "titus", _text("titus", [_block("kept")], "1/1", gen=GEN_OLD), "m1")
    _stage(handler, "titus", _text("titus", [_block("new")], "2/2", gen=GEN_NEW), "m2")
    out = _run(digest, monkeypatch, capsys)
    assert "`gone`" not in out and "`kept`" in out and "`new`" in out
    assert "missing part(s) 1 of 2" in out


@pytest.mark.parametrize("junk", ["{not json", "[1]", '{"a": 1}'])
def test_unreadable_state_shows_reports_again(home, handler, digest, monkeypatch, capsys, junk):
    _stage(handler, "titus", _text("titus", [_block("t")], "1/1"), "m1")
    _run(digest, monkeypatch, capsys, "--mark-read")
    digest.PROCESSED_LIST.write_text(junk)
    assert "`t`" in _run(digest, monkeypatch, capsys)
