#!/usr/bin/env python3
"""Surface guard: the repo must carry no deny-listed identifier.

Run: tests/run-tests.sh tests/test_pii_denylist_surface_guard.py

The enforcer's PII gate (plugins/governance-enforcer/__init__.py) refuses a
WRITE that carries a deny-listed identifier, but nothing checked the repository
that already exists — so an identifier could enter the tree by a path the gate
never saw (a redaction that missed a fragment, an import from another host, a
file added before its entry landed). This test closes that read-side gap: it
hashes every window of every tracked file against the enforcer's OWN digest set
and fails on any hit outside the one sanctioned context.

Source of truth is the enforcer module itself:

  * the digests and their lengths come from `_PII_SENSITIVE_DIGESTS` /
    `_PII_SENSITIVE_LENGTHS` — never a hand-typed list, which would go stale and
    would itself be an index of the identifiers;
  * the sanctioned context reuses `_PII_SENSITIVE_URL_ALLOWED` and
    `_PII_REPO_URL_RE`, so the repo's own public GitHub URL (whose owner segment
    embeds the surname) stays allowed exactly as it is at write time.

The scan is over `git ls-files` (TRACKED files only): a gitignored local config
legitimately holds real values and is not part of the public surface.

Cost: the window sweep is O(total tracked bytes x len(_PII_SENSITIVE_LENGTHS)),
~12 MB on this repo, so the per-file sweep is sharded across processes with a
serial fallback — measured, not assumed (see the evidence record this test
came with).

No term is ever printed — a failure names path, line and the digest's base64
prefix (already committed in the enforcer), never the identifier.
"""
import base64
import hashlib
import inspect
import json

import pytest
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# Source of truth for the deny-list is now the write-class CONTRACT
# (ops/services/fleet-governance/write_class.py) — the enforcer delegates
# PII detection to it (RS1 hoist), so the read-side guard reads the same set.
_CONTRACT = REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
_SPEC = importlib.util.spec_from_file_location("write_class_surface_guard", _CONTRACT)
assert _SPEC is not None and _SPEC.loader is not None, f"cannot load {_CONTRACT}"
wc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wc)

LENGTHS = tuple(wc._PII_SENSITIVE_LENGTHS)
DIGESTS = wc._PII_SENSITIVE_DIGESTS
URL_ALLOWED = wc._PII_SENSITIVE_URL_ALLOWED
REPO_URL_RE = wc._PII_REPO_URL_RE
OPERATOR_OK_RE = wc._PII_SENSITIVE_OK_RE

_SHA = hashlib.sha256
_SCAN_CACHE = []

# The sweep reads every tracked file. ~40 s on a free machine, but past the
# suite's 120 s default on a CPU-capped CI runner, where it then never fills
# the cache and every test that needs it times out in turn.
pytestmark = pytest.mark.timeout(900)


def _scan_once(cache_dir=None):
    """The sweep is deterministic and costs ~40 s; run it once per session."""
    if not _SCAN_CACHE:
        _SCAN_CACHE.append(_scan(cache_dir))
    return _SCAN_CACHE[0]


# Between sessions, a file whose bytes were swept CLEAN by these same rules is not swept again: a run after an
# edit costs the edited files only. The rules key covers everything the verdict depends on (deny-list, lengths,
# allow rules, this scanner's code), so a change to any of them sweeps the whole surface again. Only clean
# verdicts are kept; a finding or an unreadable file is always looked at afresh.
def _rules_key():
    parts = [repr(sorted(LENGTHS)), repr(sorted(DIGESTS)), repr(sorted(URL_ALLOWED)),
             REPO_URL_RE.pattern, str(REPO_URL_RE.flags), OPERATOR_OK_RE.pattern, str(OPERATOR_OK_RE.flags),
             inspect.getsource(_scan_file)]
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _content_key(rel):
    try:
        return _SHA((REPO / rel).read_bytes()).hexdigest()
    except OSError:
        return None                          # _scan_file decides what a missing or unreadable file means


def _read_clean(cache_dir):
    """{content hash: sanctioned hits} of the files these rules found clean, or {} when nothing usable is kept."""
    try:
        kept = json.loads((cache_dir / "clean.json").read_text())
        if kept["rules"] == _rules_key():
            return {str(k): int(v) for k, v in kept["clean"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def _write_clean(cache_dir, clean):
    tmp = cache_dir / f"clean.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps({"rules": _rules_key(), "clean": clean}))
        os.replace(tmp, cache_dir / "clean.json")
    except OSError:
        pass                                 # the next session sweeps everything again


@pytest.fixture(scope="module")
def surface(request):
    cache = getattr(request.config, "cache", None)     # absent under -p no:cacheprovider
    return _scan_once(cache.mkdir("pii-surface") if cache else None)


def _class_key(digest):
    return base64.b64encode(digest).decode()[:6]


def _tracked_files():
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z"],
        capture_output=True, check=True,
    ).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def _scan_file(rel):
    """Sweep one tracked file. Returns (unsanctioned, sanctioned, visited).

    Windows are hashed over BYTES — one encode per file instead of one per
    window. The first-byte filter (alnum only) mirrors the gate, which skips
    windows that do not start alphanumeric.
    """
    try:
        raw = (REPO / rel).read_bytes()
    except FileNotFoundError:
        # Tracked (still in the index) but absent from the worktree — a pending
        # deletion or a sparse checkout. The tracked surface IS the index, so
        # read its blob; only a file absent from BOTH is unverifiable.
        try:
            raw = subprocess.check_output(
                ["git", "-C", str(REPO), "show", ":" + rel], stderr=subprocess.DEVNULL
            )
        except (subprocess.CalledProcessError, OSError):
            # Cannot read it at all — the guard must FAIL, never report clean.
            return [(rel, 0, "READFAIL", 0)], 0, 1
    except OSError:
        # Some other read failure — the guard must FAIL, never report clean.
        return [(rel, 0, "READFAIL", 0)], 0, 1
    low = raw.lower()
    n = len(low)
    unsanctioned = []
    sanctioned = 0
    for length in LENGTHS:
        if length > n:
            continue
        for i in range(n - length + 1):
            b = low[i:i + length]
            if not (48 <= b[0] <= 57 or 97 <= b[0] <= 122):
                continue
            digest = _SHA(b).digest()
            if digest not in DIGESTS:
                continue
            ctx = low[max(0, i - 60):i + length + 40]
            if digest in URL_ALLOWED and (
                REPO_URL_RE.search(ctx.decode("utf-8", "ignore"))
                or OPERATOR_OK_RE.search(ctx.decode("utf-8", "ignore"))
            ):
                sanctioned += 1
                continue
            unsanctioned.append(
                (rel, low.count(b"\n", 0, i) + 1, _class_key(digest), length)
            )
    return unsanctioned, sanctioned, 1


def _scan(cache_dir=None):
    tracked = _tracked_files()
    known = _read_clean(cache_dir) if cache_dir else {}
    keys = {rel: _content_key(rel) for rel in tracked} if cache_dir else {}
    unsanctioned = []
    files = [rel for rel in tracked if keys.get(rel) not in known]
    skipped = [rel for rel in tracked if keys.get(rel) in known]
    sanctioned = sum(known[keys[rel]] for rel in skipped)
    visited = len(skipped)
    results = None
    try:
        from concurrent.futures import ProcessPoolExecutor
        workers = min(8, os.cpu_count() or 1)
        if workers > 1 and len(files) > 64:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                results = list(ex.map(_scan_file, files, chunksize=32))
    except Exception:                        # noqa: BLE001 — fall back, never
        results = None                       # silently skip the sweep
    if results is None:
        results = [_scan_file(rel) for rel in files]
    for u, s, v in results:
        unsanctioned.extend(u)
        sanctioned += s
        visited += v
    if cache_dir:
        clean = {keys[rel]: known[keys[rel]] for rel in skipped}
        clean.update({keys[rel]: s for rel, (u, s, _v) in zip(files, results) if not u and keys[rel]})
        _write_clean(cache_dir, clean)
    unsanctioned.sort()
    return unsanctioned, sanctioned, visited


def test_scanner_sees_the_sanctioned_repo_url_context(surface):
    """Probe the probe: the scanner must FIND the sanctioned hits.

    The repo's own public URL (README, install one-liners) embeds the
    URL-allowed entry. A scanner that silently found nothing — a bad digest
    parse, a wrong path, an empty file list — would report a clean surface. So a
    zero here is a FAILURE of the scanner, not a clean tree.
    """
    unsanctioned, sanctioned, visited = surface
    total = len(_tracked_files())
    assert visited == total, (
        f"scanned {visited}/{total} tracked files — a file was excluded by a "
        "heuristic or unreadable, so the clean verdict is meaningless"
    )
    assert sanctioned > 0, (
        "scanner found no sanctioned repo-URL hit — the deny-list parse or the "
        "file walk is broken, so its verdict is meaningless"
    )
    assert isinstance(unsanctioned, list)


def test_no_unsanctioned_denylisted_identifier_in_tracked_surface(surface):
    unsanctioned, _sanctioned, _visited = surface
    assert unsanctioned == [], (
        "deny-listed identifier in a tracked file (path, line, class, length): "
        + repr(unsanctioned)
    )


def test_known_bad_kept_verdicts_never_hide_a_finding(tmp_path, monkeypatch):
    """The kept verdicts skip only bytes these exact rules found clean: an edit, a new deny-listed term and a
    damaged store are each swept again, and a finding is never kept."""
    repo, kept = tmp_path / "repo", tmp_path / "kept"
    repo.mkdir()
    kept.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("nothing here\n")
    (repo / "b.txt").write_text("also zebrafish\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    here = sys.modules[__name__]
    swept = []
    real = _scan_file
    monkeypatch.setattr(here, "REPO", repo)
    monkeypatch.setattr(here, "LENGTHS", (6, 9))
    monkeypatch.setattr(here, "DIGESTS", {_SHA(b"walrus").digest()})
    monkeypatch.setattr(here, "_rules_key", lambda: repr((sorted(LENGTHS), sorted(DIGESTS))))
    monkeypatch.setattr(here, "_scan_file", lambda rel: (swept.append(rel), real(rel))[1])

    def scan():
        swept.clear()
        found, _sanctioned, visited = _scan(kept)
        assert visited == 2, "a skipped file still counts as visited"
        return [f[0] for f in found], sorted(swept)

    assert scan() == ([], ["a.txt", "b.txt"])
    assert scan() == ([], [])                                      # unchanged bytes: nothing to sweep
    (repo / "a.txt").write_text("a walrus\n")
    assert scan() == (["a.txt"], ["a.txt"])                        # the edited file only, and it is found
    assert scan() == (["a.txt"], ["a.txt"])                        # a finding is not kept: still reported
    monkeypatch.setattr(here, "DIGESTS", {_SHA(b"zebrafish").digest()})
    assert scan() == (["b.txt"], ["a.txt", "b.txt"])               # new rules: everything is swept again
    (kept / "clean.json").write_text("{not json")
    assert scan() == (["b.txt"], ["a.txt", "b.txt"])


def test_the_rules_key_follows_the_deny_list(monkeypatch):
    here, before = sys.modules[__name__], _rules_key()
    assert _rules_key() == before
    monkeypatch.setattr(here, "DIGESTS", set(DIGESTS) | {b"one more"})
    assert _rules_key() != before
