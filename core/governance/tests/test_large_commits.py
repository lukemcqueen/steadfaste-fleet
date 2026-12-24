"""A very large commit must be scored inside the pre-commit hook's 30 s limit.

A 123 MB merge was refused on 2026-12-24: score_progress diffed all 6 million lines,
and the store redacted the whole text to keep 64 KB. No Ollama needed: embed is faked.
"""
import difflib
import os
import random
import re
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import loop_db  # noqa: E402
import loop_scorer  # noqa: E402
from loop_db import CONTENT_CAP, SANITIZE_WINDOW, LoopDB  # noqa: E402

LEAK = "LEAK" * 8  # built at runtime: a fake credential, not a literal


@pytest.fixture
def embedded(monkeypatch):
    """Fake embed; returns the texts it was given."""
    seen = []

    def fake(text, *a, **k):
        seen.append(text)
        return [1.0, float(len(seen))]

    monkeypatch.setattr(loop_scorer, "embed", fake)
    monkeypatch.setattr(loop_scorer, "_cache_boost", lambda text: 0.0)
    return seen


# ── progress ─────────────────────────────────────────────────────────────────

def test_ordinary_sizes_get_the_same_whole_diff_as_before():
    old = [f"line {i}" for i in range(1900)]
    new = old[:100] + ["added"] + old[100:1500] + ["changed"] + old[1501:]
    assert loop_scorer._changed_region(old, new) == "\n".join(difflib.unified_diff(old, new, lineterm=""))


@pytest.mark.parametrize("lines", [9_990, 400_000])  # 9,990 each ran for a minute undivided
def test_large_pair_reaches_difflib_only_as_a_window(monkeypatch, lines):
    sizes = []
    real = difflib.unified_diff

    def spy(a, b, **k):
        sizes.append((len(a), len(b)))
        return real(a, b, **k)

    monkeypatch.setattr(difflib, "unified_diff", spy)
    old = [f"line {i}" for i in range(9_990)]
    new = [f"other {i % 977}" for i in range(lines)]
    assert loop_scorer._changed_region(old, new)
    assert sizes == [(loop_scorer.DIFF_WINDOW_LINES,) * 2]


@pytest.mark.parametrize("where", [0, 1, 150_000, 299_999])
def test_change_anywhere_in_a_large_file_is_progress(embedded, where):
    old = [f"line {i}" for i in range(300_000)]
    new = list(old)
    new[where] = "THE CHANGE"
    assert loop_scorer.score_progress("\n".join(old), "\n".join(new)) >= 5.0
    assert "+THE CHANGE" in embedded[1]


@pytest.mark.parametrize("grow", [True, False])
def test_large_file_only_extended_or_cut_is_progress(embedded, grow):
    short = [f"line {i}" for i in range(100_000)]
    long = short + ["tail"]
    pair = (short, long) if grow else (long, short)
    assert loop_scorer.score_progress(*("\n".join(p) for p in pair)) >= 5.0
    assert ("+tail" if grow else "-tail") in embedded[1]


def test_identical_large_text_is_no_progress(embedded):
    text = "\n".join(f"line {i}" for i in range(100_000))
    assert loop_scorer.score_progress(text, text + "\n") == 0.0


# ── stored content ───────────────────────────────────────────────────────────

def _stored(tmp_path, text, as_spec=False):
    db = LoopDB(str(tmp_path / "l.db"))
    try:
        db.log_cycle_with_content("t", 1, *((text, "") if as_spec else ("", text)), "", 5, 5, 5, 5, False, "CONTINUE")
        return db.get_content(loop_db.content_hash(text))
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _no_live_events(monkeypatch, tmp_path):
    monkeypatch.setattr(loop_db, "EVENTS_DIR", str(tmp_path / "events"))


SECRETS = {
    "assignment": (f'api_key = "{LEAK}', '" '),
    "assignment-colon": (f"password: '{LEAK}", "' "),
    "url": (f"postgresql://user:{LEAK}", "@host "),
    "pem": (f"-----BEGIN RSA PRIVATE KEY-----\n{LEAK}\n", "-----END RSA PRIVATE KEY----- "),
}


@pytest.mark.parametrize("kind", SECRETS)
@pytest.mark.parametrize("cut", [CONTENT_CAP - 90, CONTENT_CAP])
def test_secret_crossing_a_cut_is_not_stored(tmp_path, kind, cut):
    head, tail = SECRETS[kind]
    text = "x " * ((cut - 40) // 2) + head + "k" * 200 + tail + "z " * CONTENT_CAP
    assert "LEAK" not in _stored(tmp_path, text)
    assert "LEAK" not in _stored(tmp_path, text, as_spec=True)


@pytest.mark.parametrize("kind", SECRETS)
def test_open_secret_is_dropped_even_when_redaction_shrinks_the_window(kind):
    """Redaction can pull the window's edge under the cap, where it would be stored."""
    head, tail = SECRETS[kind]
    long_secret = 'token = "' + "s" * (CONTENT_CAP + 9000) + '" '
    room = SANITIZE_WINDOW - len(long_secret) - len(head) - 20
    text = long_secret + "x " * (room // 2) + head + "k" * 200 + tail + "z " * CONTENT_CAP
    naive = LoopDB.sanitize_code(text[:SANITIZE_WINDOW])
    assert len(naive) < CONTENT_CAP and "LEAK" in naive  # known-bad: cut, then redact
    out = LoopDB.sanitize_for_store(text)
    assert "LEAK" not in out
    assert f"truncated from {len(text)} chars" in out and len(out) <= CONTENT_CAP


W = SANITIZE_WINDOW
_B, _E = "BEGIN PRIVATE KEY-----", "END PRIVATE KEY-----"
SWALLOWED = {  # a later stage removes the opening of a secret an earlier one left open
    "url-eats-assignment": "https://example.org/ " + "x " * ((W - 100) // 2)
                           + 'password = "P@' + LEAK + "k" * 200 + '" ' + "z " * CONTENT_CAP,
    "pem-eats-assignment": "-----BEGIN PRIVATE KEY-----\n" + "x " * ((W - 150) // 2)
                           + 'password = "x-----' + _E + LEAK + "k" * 200 + '" z',
    "pem-eats-url": "-----BEGIN PRIVATE KEY-----\nhttps://a\n-----END PRIVATE KEY-----\nuser:"
                    + LEAK + "k" * W + "@h",
    "dropped-assignment-held-the-at": "https://user:" + LEAK + ' token = "x@' + "k" * W,
    "end-shares-begins-dashes": "-----BEGIN PRIVATE KEY-----END PRIVATE KEY-----" + LEAK
                                + "k " * W + "-----END PRIVATE KEY-----",
    "opening-shares-dashes-with-a-false-one":
        "-----" + _B + "-----" + _E + _B + _B + _E + LEAK + "\n" + "k" * (W + 500) + "-----" + _E + "\nz",
}


@pytest.mark.parametrize("kind", SWALLOWED)
def test_secret_whose_opening_a_later_stage_swallows_is_not_stored(kind):
    text = SWALLOWED[kind]
    assert "LEAK" not in LoopDB.sanitize_code(text)
    assert "LEAK" not in LoopDB.sanitize_for_store(text)


def _original_sanitize(code):
    """sanitize_code as it was before it was split into stages."""
    code = re.sub(r'(?i)(api_key|api_secret|token|password|secret|private_key)\s*[=:]\s*["\'][^"\']+["\']',
                  r'\1 = "***REDACTED***"', code)
    code = re.sub(r'(?i)(postgresql|mysql|mongodb|redis|amqp|https?)://[^@]+@', r'\1://***:***@', code)
    return re.sub(r'-----BEGIN\s+(RSA\s+)?PRIVATE\s+KEY-----.*?-----END\s+(RSA\s+)?PRIVATE\s+KEY-----',
                  '-----BEGIN PRIVATE KEY-----\n***REDACTED***\n-----END PRIVATE KEY-----',
                  code, flags=re.DOTALL)


def test_random_texts_never_keep_what_whole_text_redaction_removes():
    """Every filler character is unique, so anything wrongly kept is seen."""
    parts = ['password = "', "token: '", '"', "'", "@", "https://", "redis://", " ", "\n", "=",
             "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----", "END RSA PRIVATE KEY-----",
             "-----BEGIN RSA PRIVATE KEY-----", "-----"]
    rng = random.Random(20261224)
    naive_leaks = 0
    for _ in range(20_000):
        text = "".join(chr(0x4E00 + i) if rng.random() < 0.45 else rng.choice(parts)
                       for i in range(rng.randint(2, 24)))
        window = rng.randint(1, len(text))
        full = LoopDB.sanitize_code(text)
        assert full == _original_sanitize(text)
        allowed = {c for c in full if c >= "\u4e00"}
        kept = {c for c in loop_db._redacted_prefix(text, window) if c >= "\u4e00"}
        assert kept <= allowed, (text, window)
        naive = {c for c in LoopDB.sanitize_code(text[:window]) if c >= "\u4e00"}
        naive_leaks += not naive <= allowed
    assert naive_leaks > 500  # known-bad: cut, then redact, does leak on these texts


def test_only_the_window_of_a_large_text_is_redacted(monkeypatch):
    sizes = []
    real = loop_db._redact_assignments
    monkeypatch.setattr(loop_db, "_redact_assignments", lambda t: sizes.append(len(t)) or real(t))
    LoopDB.sanitize_for_store("y " * SANITIZE_WINDOW)
    assert sizes == [SANITIZE_WINDOW]


def test_marker_gives_the_original_length_when_redaction_shortened_the_text(tmp_path):
    text = 'token = "' + "s" * 9000 + '" ' + "y " * (CONTENT_CAP // 2)
    assert CONTENT_CAP < len(text) <= SANITIZE_WINDOW
    assert f"truncated from {len(text)} chars" in _stored(tmp_path, text)


def test_window_stores_the_same_text_as_redacting_everything():
    unit = 'token = "abc" x\nhttps://u:p@h/ y\n-----BEGIN PRIVATE KEY-----\nq\n-----END PRIVATE KEY-----\n'
    text = unit * (SANITIZE_WINDOW * 2 // len(unit))
    body = LoopDB.sanitize_for_store(text).split("\n[... truncated")[0]
    assert len(body) > CONTENT_CAP - 200
    assert LoopDB.sanitize_code(text).startswith(body)


def test_url_without_a_later_at_sign_is_kept():
    text = "https://example.org/a " + "x " * SANITIZE_WINDOW
    assert "https://example.org/a" in LoopDB.sanitize_for_store(text)


def test_stored_large_text_is_capped_and_a_second_cap_changes_nothing(tmp_path):
    text = "y " * SANITIZE_WINDOW
    out = _stored(tmp_path, text)
    assert len(out) == CONTENT_CAP and f"truncated from {len(text)} chars" in out
    assert loop_db.cap_content(out) == out


# ── the whole scorer, as the hook meets it ───────────────────────────────────

def test_a_merge_sized_pair_is_scored_well_inside_the_hook_limit(tmp_path):
    """The shape that was refused: ~1 MB before, millions of short lines after.

    Runs in its own process so the unfixed code is stopped, not waited for.
    """
    script = (
        "import resource, sys; sys.path.insert(0, sys.argv[1])\n"
        "resource.setrlimit(resource.RLIMIT_CPU, (20, 20))\n"  # CPU time: a busy host is no failure
        "import loop_scorer, loop_db\n"
        "loop_db.EVENTS_DIR = sys.argv[2] + '/events'\n"
        "loop_scorer.embed = lambda text, *a, **k: [1.0, float(len(text))]\n"
        "loop_scorer._cache_boost = lambda text: 0.0\n"
        # few distinct lines, each repeated just under difflib's 1% "popular" cut-off:
        # that is what makes the whole diff slow, as repeated JSON lines do
        "old = '\\n'.join(f'  \"k{i * 7 % 151}\",' for i in range(40000))\n"
        "new = '\\n'.join(f'  \"k{i % 151}\",' for i in range(1500000))\n"
        "r = loop_scorer.full_score(spec='s', output=new, previous=old,\n"
        "                           task_id='t', cycle_num=1, db_path=sys.argv[2] + '/l.db')\n"
        "assert r['progress'] > 0 and not r.get('log_error'), r\n"
    )
    done = subprocess.run([sys.executable, "-c", script, os.path.join(HERE, ".."), str(tmp_path)],
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, (done.returncode, done.stderr)
