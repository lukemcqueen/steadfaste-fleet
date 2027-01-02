"""Review convergence (operator 2026-12-09, task_event #471).

"Error on the side of skipping a review vs. OVER reviewing." Contract under test, all
hermetic (temp DB, stubbed reviewer — never the network, never HOME state):

  * adversarial-review.py prints ONE decision line after recording: blocking =
    critical/high, and unparseable reviewer output counts as blocking;
  * --re-review is delta-only: a CONSTANT script-authored preamble sits directly above
    the marker; the prior round's blocking findings go BELOW it, as data;
  * a round cap (FLEET_REVIEW_REREVIEW_CAP, default 1) refuses a further --re-review
    with NO model call — exit 0 when nothing blocks, exit 3 when critical/high remain;
  * close gate: MEDIUM never blocks, but an unfixed MEDIUM must be named in the close
    note (`Known limits: <id> — <reason>`) and is then recorded as a known-limit event.

Run: python3 -m pytest tests/test_review_convergence.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_SCRIPT = REPO / "ops" / "scripts" / "orch-bus" / "adversarial-review.py"
_SERVER = REPO / "mcp-servers" / "loop-gov-mcp.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


adv = _load(_SCRIPT, "adv_review_convergence")


def _reply(findings, verdict=None):
    v = verdict or ("FINDINGS" if findings else "CLEAN")
    return "```json\n" + json.dumps({"cycle_id": 7, "verdict": v, "findings": findings,
                                     "summary": "s"}) + "\n```"


HIGH = {"finding_id": "ADV-7-1", "severity": "high", "target": "a.py", "recommendation": "fix"}
MED = {"finding_id": "ADV-7-2", "severity": "medium", "target": "b.py", "recommendation": "doc"}
LOW = {"finding_id": "ADV-7-3", "severity": "low", "target": "c.md", "recommendation": "word"}


class _Model:
    """Stub for _call_model: records every call, answers a canned reply."""

    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def __call__(self, prompt, db_path=None, *, depth="deep"):
        self.prompts.append(prompt)
        return self.reply


@pytest.fixture
def env(tmp_path, monkeypatch):
    material = tmp_path / "plan.md"
    material.write_text("# plan\nthe reviewed material\n")
    monkeypatch.setattr(adv, "_reviewer_name", lambda: "stub-model")
    monkeypatch.delenv("FLEET_REVIEW_REREVIEW_CAP", raising=False)

    def run(*extra, reply=_reply([])):
        model = _Model(reply)
        monkeypatch.setattr(adv, "_call_model", model)
        monkeypatch.setattr(sys, "argv", [
            "adversarial-review.py", "--db", str(tmp_path / "lg.db"), "--cycle-id", "7",
            "--reviewer-id", "t", "--material-file", str(material), *extra])
        rc = adv.main()
        return rc, model
    return run


def _last_line(capsys):
    out = capsys.readouterr().out.strip().splitlines()
    return out[-1] if out else ""


# ── (a) decision line ─────────────────────────────────────────────────────────

def test_decision_line_blocking(env, capsys):
    rc, _ = env("--review", reply=_reply([HIGH, MED, LOW]))
    assert rc == 0
    assert _last_line(capsys) == \
        "review: 1 blocking (critical/high) — fix them; at most one --re-review"


def test_decision_line_advisory_only(env, capsys):
    rc, _ = env("--review", reply=_reply([MED, LOW], verdict="FINDINGS"))
    assert rc == 0
    assert _last_line(capsys) == (
        'review: no blocking findings — proceed; 1 medium must be fixed or documented '
        'under "Known limits"; 1 low advisory (fold only if trivial; never re-review for them)')


def test_decision_line_unparseable_counts_as_blocking(env, capsys):
    rc, _ = env("--review", reply="the reviewer rambled and emitted no JSON")
    assert rc == 0
    assert _last_line(capsys).startswith("review: 1 blocking (critical/high)")


def test_unknown_severity_is_blocking():
    assert len(adv._blocking_of(json.dumps([{"finding_id": "x"}]), "FINDINGS")) == 1
    assert adv._blocking_of("[]", "CLEAN") == []


# ── (b) delta-only re-review prompt ───────────────────────────────────────────

def test_rereview_prompt_structure(env, capsys):
    env("--review", reply=_reply([HIGH, MED]))
    capsys.readouterr()
    rc, model = env("--re-review", "--dry-run")
    assert rc == 0 and not model.prompts, "dry-run must not call the model"
    prompt = capsys.readouterr().out
    template = adv.TEMPLATE.read_text()
    cut = template.rindex(adv.MARKER)
    instructions = template[:cut] + adv.REREVIEW_PREAMBLE.format(round=1)
    # EXACT: nothing but the template and the constant precedes the marker.
    assert prompt.startswith(instructions + adv.MARKER), "instruction region drifted"
    assert "re-review round 1" in instructions
    below = prompt[len(instructions + adv.MARKER):]
    assert adv.PRIOR_FINDINGS_OPEN in below and adv.PRIOR_FINDINGS_CLOSE in below
    block = below.split(adv.PRIOR_FINDINGS_OPEN, 1)[1].split(adv.PRIOR_FINDINGS_CLOSE, 1)[0]
    assert json.loads(block) == [HIGH], "only the prior BLOCKING findings are carried"
    assert below.index(adv.PRIOR_FINDINGS_CLOSE) < below.index("the reviewed material")


def test_plain_prompt_unchanged():
    template = adv.TEMPLATE.read_text()
    assert adv.assemble_prompt("M") == f"{template}\nM\n"


def test_preamble_is_constant_text():
    text = adv.REREVIEW_PREAMBLE.format(round=3)
    assert adv.MARKER not in text
    for must in ("ONLY", "UNRESOLVED", "NEW critical or high", "Never report medium"):
        assert must in text, must


def test_first_rereview_calls_model_with_round_one(env, capsys):
    env("--review", reply=_reply([HIGH]))
    rc, model = env("--re-review", reply=_reply([]))
    assert rc == 0 and len(model.prompts) == 1
    assert "RE-REVIEW ROUND 1" in model.prompts[0]
    assert _last_line(capsys).startswith("review: no blocking findings")


# ── (c) round cap ─────────────────────────────────────────────────────────────

def test_cap_reached_clean_exits_0_without_model_call(env, capsys):
    env("--review", reply=_reply([HIGH]))
    env("--re-review", reply=_reply([MED]))          # the one allowed re-review
    capsys.readouterr()
    rc, model = env("--re-review", reply=_reply([HIGH]))
    assert rc == 0 and not model.prompts, "past the cap there is NO model call"
    assert _last_line(capsys) == \
        "review: round cap reached for cycle 7 — stop reviewing and proceed"


def test_cap_reached_blocking_exits_3_without_model_call(env, capsys):
    env("--review", reply=_reply([HIGH]))
    env("--re-review", reply=_reply([HIGH, dict(HIGH, finding_id="ADV-7-9")]))
    capsys.readouterr()
    rc, model = env("--re-review", reply=_reply([]))
    assert rc == 3 and not model.prompts
    assert _last_line(capsys) == (
        "review: round cap reached for cycle 7 with 2 unresolved critical/high finding(s) "
        "— fix them if you can; otherwise stop and put them to the operator in one message; "
        "do not review again")


def test_cap_env_override(env, capsys, monkeypatch):
    monkeypatch.setenv("FLEET_REVIEW_REREVIEW_CAP", "2")
    env("--review", reply=_reply([HIGH]))
    env("--re-review", reply=_reply([HIGH]))
    rc, model = env("--re-review", reply=_reply([]))
    assert rc == 0 and len(model.prompts) == 1, "cap 2 allows a second re-review"
    assert "RE-REVIEW ROUND 2" in model.prompts[0]
    rc, model = env("--re-review", reply=_reply([]))
    assert not model.prompts, "the third is refused"
    monkeypatch.setenv("FLEET_REVIEW_REREVIEW_CAP", "0")
    capsys.readouterr()
    rc, model = env("--re-review", reply=_reply([]))
    assert rc == 0 and not model.prompts
    assert "round cap reached" in _last_line(capsys)


def test_cap_env_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("FLEET_REVIEW_REREVIEW_CAP", "lots")
    assert adv._rereview_cap() == 1
    monkeypatch.setenv("FLEET_REVIEW_REREVIEW_CAP", "-2")
    assert adv._rereview_cap() == 1


# ── close gate: medium is documented, not blocking ────────────────────────────

@pytest.fixture
def gov(tmp_path):
    mod = _load(_SERVER, "loop_gov_convergence_under_test")
    mod.LOOP_DB = tmp_path / "loop-governance.db"
    mod.GOVERNANCE_STATE_DIR = tmp_path / "state"
    return mod


def _text(res):
    return "".join(getattr(c, "text", "") for c in res.content)


def _known_limit_events(gov):
    conn = sqlite3.connect(str(gov.LOOP_DB))
    try:
        return [r[0] for r in conn.execute(
            "SELECT detail FROM task_events WHERE event_type='issue_recorded'"
            " AND detail LIKE '(known-limit)%'").fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def test_close_medium_undocumented_is_refused(gov):
    block, annot = gov._blocking_findings(json.dumps([MED, LOW]))
    assert block == [], "MEDIUM never blocks as a finding"
    cycle = {"id": 7, "outcome_note": "did the thing", "close_note": ""}
    res = gov._medium_gate(gov._medium_findings(annot, 7), cycle)
    assert res is not None
    text = _text(res)
    assert "ADV-7-2" in text and "ADV-7-3" not in text, "only the MEDIUM is demanded"
    assert "Known limits: ADV-7-2 — <what the limit is and why not fixed>" in text
    assert "_known_limits" not in cycle


def test_close_medium_documented_is_accepted_and_recorded(gov):
    _, annot = gov._blocking_findings(json.dumps([MED, LOW]))
    cycle = {"id": 7, "outcome_note": "did the thing",
             "close_note": "Known limits: ADV-7-2 — rare path, needs a schema change"}
    assert gov._medium_gate(gov._medium_findings(annot, 7), cycle) is None
    assert gov._record_known_limits("task-x", cycle) == 1
    events = _known_limit_events(gov)
    assert len(events) == 1
    assert "[medium]" in events[0] and "ADV-7-2" in events[0]
    assert "disposition=Known limits: ADV-7-2 — rare path, needs a schema change" in events[0]
    assert "target=b.py" in events[0] and "recommendation=doc" in events[0]


def test_close_low_only_needs_nothing(gov):
    _, annot = gov._blocking_findings(json.dumps([LOW, {"severity": "info"}]))
    cycle = {"id": 7, "outcome_note": "", "close_note": ""}
    assert gov._medium_gate(gov._medium_findings(annot, 7), cycle) is None
    assert gov._record_known_limits("task-x", cycle) == 0
    assert _known_limit_events(gov) == []


def test_close_high_still_blocks_and_unknown_fails_closed(gov):
    block, _ = gov._blocking_findings(json.dumps([HIGH, MED]))
    assert [f["finding_id"] for f in block] == ["ADV-7-1"]
    block, _ = gov._blocking_findings(json.dumps([{"finding_id": "nosev"}]))
    assert len(block) == 1
    block, _ = gov._blocking_findings("{not json")
    assert len(block) == 1


def test_medium_without_id_gets_a_citable_name(gov):
    _, annot = gov._blocking_findings(json.dumps([{"severity": "medium", "target": "t"}]))
    res = gov._medium_gate(gov._medium_findings(annot, 9), {"id": 9, "outcome_note": "", "close_note": ""})
    assert "Known limits: ADV-9-m1 —" in _text(res)


def test_close_wiring_records_only_after_every_gate():
    src = _SERVER.read_text()
    end = src[src.index("def _end_change("):src.index("def _receipt_close_note(")]
    order = [end.index("return blob_block"), end.index("_range_medium_findings(lock"),
             end.index("_medium_gate(_mediums, cycle_data)"),
             end.index("_record_known_limits("), end.index("_release_lock(args)")]
    assert order == sorted(order), "mediums are checked after the blob pass, recorded before release"
    assert '"close_note": str(args.get("note") or "")' in end
    gate = src[src.index("def _adversarial_review_gate("):src.index("def _end_change(")]
    assert gate.count("return _collect_mediums(_annot, cycle) if medium_gate else None") == 2
    assert "force=True, medium_gate=False" in src, "rereview_change does not collect mediums"
    # ONE blob-set resolution, shared by the per-blob pass and the known-limits check.
    assert src.count("_session_push_blobs(repo") == 2


# ── blob-level mediums (the per-blob close path) ──────────────────────────────

_TEMPLATE_TEXT = "fixed rules for the test\n=== REVIEWED MATERIAL ===\n"
BLOBS = {"a.py": "sha-aaaaaaaa1111", "b.py": "sha-bbbbbbbb2222"}


def _blob_reply(findings):
    return json.dumps({"verdict": "CLEAN" if all(
        f.get("severity") not in ("critical", "high") for f in findings) else "FINDINGS",
        "findings": findings, "summary": "s"})


@pytest.fixture
def ranged(gov, monkeypatch):
    """The close's range resolution pointed at a fixed blob set; no git, no network."""
    monkeypatch.setattr(gov, "_lock_repo", lambda lock: Path("/nonexistent-repo"))
    monkeypatch.setattr(gov, "_session_push_blobs",
                        lambda repo, sid, **_: ("base", dict(BLOBS), [], set(), []))
    monkeypatch.setattr(gov, "_review_template_text", lambda repo: _TEMPLATE_TEXT)
    return gov


class _BlobReviewer:
    def __init__(self, by_path):
        self.by_path, self.calls = by_path, []

    def __call__(self, sha, path, material):
        self.calls.append(sha)
        return self.by_path.get(path, _blob_reply([]))


def _blob_pass(gov, reviewer):
    conn = gov._db()
    try:
        return gov._review_uncovered_blobs(
            dict(BLOBS), reviewer=reviewer,
            material_for=lambda sha, path: f"[{path}] diff", cap=12, budget_s=60.0,
            conn=conn, rules_rev=gov._rules_rev(_TEMPLATE_TEXT))
    finally:
        conn.close()


def _close(gov, reviewer, cycle):
    """The close's tail as _end_change runs it: blob pass, then the medium check."""
    pb = _blob_pass(gov, reviewer)
    assert not pb["blocking"], pb
    mediums = gov._merge_mediums(cycle.get("_mediums") or [],
                                 gov._range_medium_findings({"session_id": "s"}, cycle["id"]))
    return gov._medium_gate(mediums, cycle)


BLOB_MED = {"finding_id": "ADV-B-1", "severity": "medium", "target": "b.py:3",
            "recommendation": "handle the rare path"}


def test_blob_medium_refused_then_documented_without_re_review(ranged):
    gov = ranged
    rev = _BlobReviewer({"b.py": _blob_reply([BLOB_MED])})
    cycle = {"id": 7, "outcome_note": "work done", "close_note": ""}
    res = _close(gov, rev, cycle)
    assert res is not None and "ADV-B-1" in _text(res)
    assert len(rev.calls) == 2, "first close judges both blobs"

    cycle = {"id": 7, "outcome_note": "work done",
             "close_note": "Known limits: ADV-B-1 — rare path, tracked separately"}
    assert _close(gov, rev, cycle) is None
    assert len(rev.calls) == 2, "the retry must NOT re-review any blob"
    assert gov._record_known_limits("task-x", cycle) == 1
    events = _known_limit_events(gov)
    assert len(events) == 1 and "ADV-B-1" in events[0]
    assert "disposition=Known limits: ADV-B-1 — rare path, tracked separately" in events[0]


def test_blob_medium_without_id_gets_a_stable_sha_scoped_id(ranged):
    gov = ranged
    rev = _BlobReviewer({"b.py": _blob_reply([{"severity": "medium", "target": "b.py"}])})
    cycle = {"id": 7, "outcome_note": "", "close_note": ""}
    first = _text(_close(gov, rev, cycle))
    again = _text(_close(gov, rev, {"id": 7, "outcome_note": "", "close_note": ""}))
    assert "ADV-7-sha-bbbb-m1" in first and "ADV-7-sha-bbbb-m1" in again


def test_medium_at_both_levels_is_demanded_and_recorded_once(ranged):
    gov = ranged
    rev = _BlobReviewer({"b.py": _blob_reply([BLOB_MED])})
    cycle = {"id": 7, "outcome_note": "", "close_note": "",
             "_mediums": gov._medium_findings([dict(BLOB_MED)], 7)}
    text = _text(_close(gov, rev, cycle))
    assert text.count("Known limits: ADV-B-1 —") == 1, text
    cycle = {"id": 7, "outcome_note": "Known limits: ADV-B-1 — accepted", "close_note": "",
             "_mediums": gov._medium_findings([dict(BLOB_MED)], 7)}
    assert _close(gov, rev, cycle) is None
    assert gov._record_known_limits("task-x", cycle) == 1
    assert len(_known_limit_events(gov)) == 1


def test_low_only_blob_range_needs_nothing(ranged):
    gov = ranged
    rev = _BlobReviewer({"a.py": _blob_reply([dict(LOW)])})
    cycle = {"id": 7, "outcome_note": "", "close_note": ""}
    assert _close(gov, rev, cycle) is None
    assert gov._record_known_limits("task-x", cycle) == 0


def test_findings_verdict_with_only_a_medium_is_not_re_reviewed(ranged):
    """A reviewer still on the old rule may say FINDINGS for a medium-only blob: the
    blob is covered (nothing blocks), so the documentation retry costs no call."""
    gov = ranged
    reply = json.dumps({"verdict": "FINDINGS", "findings": [BLOB_MED], "summary": "s"})
    rev = _BlobReviewer({"b.py": reply})
    assert _close(gov, rev, {"id": 7, "outcome_note": "", "close_note": ""}) is not None
    calls = len(rev.calls)
    assert _close(gov, rev, {"id": 7, "outcome_note": "ADV-B-1 — known", "close_note": ""}) is None
    assert len(rev.calls) == calls


# ── --show: print a cycle's findings (2026-12-17 tooling gap) ─────────────────

def _seed_review(db, cycle, reviewer, findings, verdict="FINDINGS", ts="2026-12-17T04:46:08+00:00"):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS adversarial_reviews (review_id TEXT PRIMARY KEY,"
        " cycle_id INTEGER NOT NULL UNIQUE, reviewer_id TEXT NOT NULL, reviewer_model TEXT NOT NULL,"
        " verdict TEXT NOT NULL, findings_json TEXT NOT NULL, summary TEXT, ts TEXT NOT NULL,"
        " fingerprint TEXT)")
    conn.execute("INSERT INTO adversarial_reviews VALUES (?,?,?,?,?,?,?,?,NULL)",
                 (f"r{cycle}", cycle, reviewer, "m", verdict, json.dumps(findings), "sum", ts))
    conn.commit()
    conn.close()


def test_show_prints_findings_with_kst_time_and_blocking_mark(tmp_path):
    db = tmp_path / "l.db"
    _seed_review(db, 41, "plan-x", [dict(HIGH, evidence="the quoted evidence"), MED])
    text, rc = adv.show_review(db, 41)
    assert rc == 0
    assert "2026-12-17 13:46:08 KST" in text and "Z" not in text.split("\n")[0]
    assert "ADV-7-1] HIGH (BLOCKING)" in text and "evidence: the quoted evidence" in text
    assert "ADV-7-2] MEDIUM" in text and "MEDIUM (BLOCKING)" not in text


def test_show_unreviewed_cycle_exits_nonzero(tmp_path):
    db = tmp_path / "l.db"
    _seed_review(db, 41, "plan-x", [])
    text, rc = adv.show_review(db, 99)
    assert rc == 1 and "no review recorded" in text


def test_show_is_wired_to_the_cli(tmp_path):
    import subprocess
    db = tmp_path / "l.db"
    _seed_review(db, 41, "plan-x", [HIGH])
    out = subprocess.run([sys.executable, str(_SCRIPT), "--show", "41", "--db", str(db)],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "ADV-7-1" in out.stdout


# ── close gate: plan-review critical/high must be dispositioned ──────────────

def _plan_cycle(gov, reviewer, findings, note=""):
    _seed_review(gov.LOOP_DB, 7, reviewer, findings)
    return {"id": 7, "outcome_note": "", "close_note": note}


def test_plan_review_high_undocumented_refuses_the_close(gov):
    res = gov._plan_review_gate(_plan_cycle(gov, "plan-x", [HIGH]))
    assert res is not None and "ADV-7-1" in _text(res) and "--show 7" in _text(res)


@pytest.mark.parametrize("line", ["Known limits: ADV-7-1 — accepted, see plan Risks",
                                  "Fixed: ADV-7-1 — allowlist added in abc123"])
def test_plan_review_high_documented_passes(gov, line):
    assert gov._plan_review_gate(_plan_cycle(gov, "plan-x", [HIGH], note=line)) is None


def test_disposed_plan_finding_still_requires_an_independent_range_review(gov):
    cycle = _plan_cycle(gov, "plan-x", [HIGH], note="Fixed: ADV-7-1 — corrected the implementation")
    assert gov._plan_review_gate(cycle) is None
    review = gov._stored_review(cycle["id"])
    assert not gov._blocking_range_verdict(review)
    assert not gov._requires_bulk_review(cycle["id"], review)
    assert gov._blocking_range_verdict({**review, "reviewer_id": "adv-review-abc123"})
    assert gov._blocking_range_verdict({**review, "reviewer_id": "range-fixture"})
    assert gov._blocking_range_verdict({**review, "fingerprint": "actual-code-review"})


@pytest.mark.parametrize("line", ["ADV-7-1 not addressed", "see ADV-7-1", "Known limits: ADV-7-10 — other",
                                  "Fixed ADV-7-1"])
def test_plan_review_note_must_use_the_disposition_form(gov, line):
    """A bare mention, a longer id sharing the prefix, or a missing colon is no disposition."""
    assert gov._plan_review_gate(_plan_cycle(gov, "plan-x", [HIGH], note=line)) is not None


def test_plan_review_medium_only_and_close_time_rows_are_not_gated(gov):
    assert gov._plan_review_gate(_plan_cycle(gov, "plan-x", [MED, LOW])) is None
    gov.LOOP_DB.unlink()
    assert gov._plan_review_gate(_plan_cycle(gov, "adv-review-abc123", [HIGH])) is None


def test_plan_review_gate_runs_before_the_close_time_review():
    src = _SERVER.read_text()
    end = src[src.index("def _end_change("):src.index("def _receipt_close_note(")]
    assert end.index("_plan_review_gate(") < end.index("_adversarial_review_gate(")


def test_plan_gate_logs_when_it_cannot_read_the_review(gov, caplog, monkeypatch):
    """The gate stays non-raising, but a skipped gate is no longer silent (ADV-15369-2)."""
    gov.LOOP_DB.write_text("not a database")
    # Other gate tests silence this shared logger when they are imported (level above CRITICAL,
    # propagate off) to keep the production log clean, so in a full run nothing reached caplog
    # and this failed by collection order. Listen on the logger itself, for this test only.
    monkeypatch.setattr(gov.log, "propagate", True)
    with caplog.at_level("WARNING", logger=gov.log.name):
        assert gov._plan_review_gate({"id": 7, "outcome_note": "", "close_note": ""}) is None
    assert "plan-review gate: cannot read" in caplog.text
