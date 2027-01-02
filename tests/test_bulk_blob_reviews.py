"""A production review batch credits only explicit verdicts for its exact blobs."""
import hashlib
import importlib.util
import json
import os
import sqlite3
import time
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


SERVER = Path(os.environ.get("SERVER_UNDER_TEST") or
              Path(__file__).resolve().parents[1] / "mcp-servers" / "loop-gov-mcp.py")


def _set_review_clock(mod, monkeypatch, monotonic):
    clock = SimpleNamespace(monotonic=monotonic)
    monkeypatch.setattr(mod, "time", clock)
    monkeypatch.setattr(sys.modules[mod._bulk_git_timeout.__module__], "time", clock)


@pytest.fixture
def batch(monkeypatch, tmp_path, request):
    spec = importlib.util.spec_from_file_location("loop_gov_bulk_review", SERVER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LOOP_DB", tmp_path / "loop.db")
    monkeypatch.setattr(mod, "GOVERNANCE_STATE_DIR", tmp_path)
    mod._SCHEMA_DONE.clear()
    mod._db().close()

    blobs = {f"f{i:02}.py": f"{i + 1:040x}" for i in range(14)}
    diffs = {path: f"diff for {path}\n+new line\n" for path in blobs}

    def git(_repo, *args, **_kwargs):
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "test"
        if args == ("rev-parse", "--short", "HEAD"):
            return "test-head"
        if args == ("rev-parse", "HEAD"):
            return "test-head"
        if args == ("remote",):
            return "origin"
        if args == ("remote", "get-url", "origin"):
            return "."
        if args[:3] == ("rev-parse", "--verify", "--quiet") and args[3].startswith("refs/remotes/origin/main"):
            return "test-base"
        if args[:1] == ("merge-base",):
            return "test-base"
        if args[:1] == ("status",):
            return ""
        if args[:2] == ("diff", "--name-only"):
            return "\n".join(blobs)
        if args[:2] == ("--literal-pathspecs", "ls-tree"):
            return ""
        pytest.fail(f"unexpected Git command: {args}")

    def patch(_repo, path, args, _deadline):
        assert args[:2] == ("--literal-pathspecs", "diff"), args
        assert "test-base..test-head" in args
        return diffs[path]

    def objects(_repo, _base, _head, **_kwargs):
        return {path: ("100644", "100644" if sha != mod.BLOB_DELETED else "000000",
                       hashlib.sha1(diffs[path].encode()).hexdigest(), sha)
                for path, sha in blobs.items()}

    if not getattr(request, "param", False):
        monkeypatch.setattr(mod, "_git_capture", git)
        monkeypatch.setattr(mod, "_bulk_patch", patch)
        monkeypatch.setattr(mod, "_range_objects", objects)
        monkeypatch.setattr(mod, "_bulk_repo_key", lambda repo, deadline=None: str(repo / ".git"))
        monkeypatch.setattr(mod, "_range_blobs", lambda *_: dict(blobs))
        monkeypatch.setattr(mod, "_session_push_blobs",
                            lambda *_, **__: ("test-base", blobs, [], set(), []))
    monkeypatch.setattr(mod, "_blob_material",
                        lambda *_: pytest.fail("production must not fan out per file"))
    template = (f"Inline mention `{mod.REVIEW_MARKER}` with more instructions.\n"
                f"Severity rules still apply.\n{mod.REVIEW_MARKER}")
    return mod, template, blobs, diffs


def _response(mod, prompt):
    instructions, marker, material = prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")
    assert marker
    assert "Severity rules still apply." in instructions
    return [{"path": file["path"], "blob_sha": file["blob_sha"], "verdict": "CLEAN", "findings": []}
            for file in json.loads(material)["files"]]


def _finding(severity, finding_id="ADV-test-1", target="f00.py", evidence="diff for f00.py"):
    return {"finding_id": finding_id, "severity": severity, "technique": "unverified-claim",
            "target": target, "evidence": evidence, "recommendation": "fix the covered change"}


def _judge(batch, responder, repo=Path("/tmp"), *, recheck_blockers=False):
    mod, template, _, _ = batch
    ctx = {"head_sha": "test-head", "recheck_blockers": recheck_blockers}
    return mod._complete_blob_reviews(repo, template, ctx,
                                      lambda prompt, timeout: responder(prompt), cap=mod.CLOSE_BLOBS_PER_WINDOW,
                                      reviewer_label="test:reviewer", bulk=True)


@pytest.mark.parametrize("failure", ["429", "empty", "malformed", "bad-envelope", "reset", "url-reset",
                                     "timeout", "url-timeout"])
def test_bulk_retries_identical_request_and_reuses_accepted_rows(batch, monkeypatch, caplog, failure):
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    mod, _, blobs, diffs = batch
    for number in range(len(blobs), 16):
        path = f"f{number:02}.py"
        blobs[path] = f"{number + 1:040x}"
        diffs[path] = "+related change\n"
    requests, waits = [], []
    monkeypatch.setattr(mod.time, "sleep", waits.append)

    def transport(prompt):
        requests.append(prompt)
        if len(requests) == 1:
            if failure == "429":
                raise HTTPError("https://example.invalid", 429, "private", {"Retry-After": "7"}, None)
            if failure == "reset":
                raise ConnectionResetError("private")
            if failure == "url-reset":
                raise URLError(ConnectionResetError("private"))
            if failure == "timeout":
                raise TimeoutError("private")
            if failure == "url-timeout":
                raise URLError(TimeoutError("private"))
            if failure == "bad-envelope":
                monkeypatch.setattr(mod, "_reviewer_api_key", lambda: "private")
                monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: BytesIO(b"private"))
                return mod._call_reviewer_llm(prompt, model="fixture", timeout=10)
            return "" if failure == "empty" else "{private"
        return json.dumps({"files": _response(mod, prompt)})

    assert not _judge(batch, transport)["remaining"]
    assert len(requests) == 2 and requests[0] == requests[1]
    assert len(_response(mod, requests[0])) == 16
    assert waits == [7 if failure == "429" else 1]
    assert "private" not in caplog.text
    assert not _judge(batch, lambda _: pytest.fail("accepted batch was sent again"))["remaining"]


def test_bulk_refuses_exhausted_and_out_of_window_retries(batch, monkeypatch):
    from urllib.error import HTTPError

    mod, _, blobs, _ = batch
    waits, requests = [], []
    monkeypatch.setattr(mod.time, "sleep", waits.append)

    def rate_limited(prompt):
        requests.append(prompt)
        raise HTTPError("https://example.invalid", 429, "private", {"Retry-After": "3600"}, None)

    assert _judge(batch, rate_limited)["remaining_paths"] == sorted(blobs)
    assert len(requests) == 1 and not waits
    result = _judge(batch, lambda _: "")
    assert result["remaining_paths"] == sorted(blobs) and not result["calls"]
    assert waits == [1, 2]
    from urllib.error import URLError
    for error in (ConnectionResetError("private"), TimeoutError("private"), URLError(TimeoutError("private"))):
        waits.clear()

        def disconnected(_prompt):
            raise error

        result = _judge(batch, disconnected)
        assert result["remaining_paths"] == sorted(blobs) and not result["calls"]
        assert waits == [1, 2]


@pytest.mark.parametrize("exhausted", [False, True])
def test_codex_transient_retries_and_resumes_exact_batch(batch, monkeypatch, exhausted):
    from fleet_lib import codex_reviewer
    from fleet_lib.codex_rpc import CodexRPCTransient

    mod, template, blobs, _ = batch
    attempts, waits = [], []
    monkeypatch.setattr(mod.time, "sleep", waits.append)
    monkeypatch.setattr(codex_reviewer, "_setting", lambda name, env, default="": default)

    def transport(_command, prompt, *, model, timeout, env):
        attempts.append((model, prompt))
        if len(attempts) == 1 or exhausted:
            raise CodexRPCTransient("Codex reviewer HTTP 429")
        return json.dumps({"files": _response(mod, prompt)}), {}

    monkeypatch.setattr(codex_reviewer, "run_isolated_review", transport)

    def review(prompt, timeout):
        return mod._call_codex_close(prompt, "deep", timeout)

    def close():
        return mod._complete_blob_reviews(Path("/tmp"), template, {"head_sha": "test-head"},
                                          review, cap=16, bulk=True, reviewer_label="fixture")

    result = close()
    assert waits == ([1, 2] if exhausted else [1])
    assert len(attempts) == len(waits) + 1 and len(set(attempts)) == 1
    assert attempts[0][0] == codex_reviewer.ASTRA_MODEL
    if exhausted:
        assert not result["bulk_rows"] and result["remaining_paths"] == sorted(blobs)
    else:
        assert not result["remaining"]
        assert close()["bulk_coverage"] == result["bulk_coverage"]
        assert len(attempts) == 2


@pytest.mark.skipif(os.getenv("FLEET_LIVE_CODEX_REVIEW") != "1", reason="requires a live Codex subscription")
@pytest.mark.timeout(240)
@pytest.mark.parametrize("batch", [True], indirect=True)
def test_live_codex_bulk_review(batch, tmp_path):
    """Opt-in synthetic Git range through the real isolated Codex reviewer and temporary ledger."""
    mod, _, _, _ = batch

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    for n in range(16):
        (tmp_path / f"reference-{n:02}.md").write_text(f"# Reference {n + 1}\n\nExample number {n + 1}.\n")
    git("add", "--", "reference-*.md")
    git("commit", "-qm", "fixture")
    head = git("rev-parse", "HEAD")
    blobs = {path: obj[3] for path, obj in mod._range_objects(tmp_path, base, head).items()}
    template = mod._review_template_text(tmp_path)
    assert template and len(blobs) == 16
    label = mod.codex_reviewer_label(depth="deep")
    ctx = {"rules_rev": mod._bulk_rules_rev(template), "review_depth": "deep", "sections": True}

    def review(prompt, timeout):
        return mod._call_codex_close(prompt, "deep", timeout)

    def close():
        return mod._review_bulk(tmp_path, base, head, blobs, template, ctx, review,
                                16, time.monotonic() + 220, label)

    first = close()
    assert first["calls"] == 16 and not first["remaining"]
    assert first["bulk_coverage"][3] == blobs
    assert {row["reviewer_model"] for row in first["bulk_rows"].values()} == {label}
    second = close()
    assert second["calls"] == 0 and second["bulk_coverage"] == first["bulk_coverage"]
    with mod._db() as conn:
        calls = conn.execute("SELECT reviewer_model FROM review_calls").fetchall()
    assert [row[0] for row in calls] == [label]
    print(f"model={label} exact={len(blobs)} reused={len(second['bulk_rows'])} calls={len(calls)}")


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_audit_sized_patch_resumes_at_exact_section_after_transport_failure(batch, tmp_path, monkeypatch):
    mod, template, _, _ = batch

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    path = "audit.txt"
    line = ('{"entry":"العربية","value":"' + "x" * 213 + '"}\n').encode()
    (tmp_path / path).write_bytes(line * (28 * 1024 * 1024 // len(line)))
    git("add", path)
    git("commit", "-q", "-m", "audit")
    head = git("rev-parse", "HEAD")
    blobs = {path: git("rev-parse", f"HEAD:{path}")}
    requests = []
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)

    def review(prompt, timeout):
        entry, = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])["files"]
        requests.append(entry)
        if len(requests) in (2, 3, 4):
            return ""
        verdict, = _response(mod, prompt)
        verdict["part_id"] = entry["part_id"]
        return json.dumps({"files": [verdict]})

    def close():
        ctx = {"sections": True, "rules_rev": mod._bulk_rules_rev(template)}
        return mod._review_bulk(tmp_path, base, head, blobs, template, ctx, review,
                                16, time.monotonic() + 60, "fixture")

    first = close()
    assert first["verdicts"] == {path: "PARTIAL"}
    assert requests[0]["parts"] > 170
    assert not close()["calls"]
    assert close()["verdicts"] == {path: "PARTIAL"}
    assert [entry["part"] for entry in requests] == [1, 2, 2, 2, 2]
    assert all(entry == requests[1] for entry in requests[1:])
    assert requests[0]["part_id"] != requests[1]["part_id"]
    assert all(entry["blob_sha"] == blobs[path] for entry in requests)


def test_an_accepted_path_does_not_cover_a_later_path_with_the_same_blob(batch):
    mod, _, blobs, diffs = batch
    requests = []

    def responder(prompt):
        files = _response(mod, prompt)
        requests.append([file["path"] for file in files])
        return json.dumps({"files": files})

    assert not _judge(batch, responder)["remaining"]
    blobs["later.py"] = blobs["f00.py"]
    diffs["later.py"] = "diff for later.py\n+new line\n"
    assert not _judge(batch, responder)["remaining"]
    assert requests == [[f"f{i:02}.py" for i in range(14)], ["later.py"]]


def test_more_aliases_than_one_batch_get_independent_verdicts(batch, monkeypatch, tmp_path):
    mod, _, blobs, diffs = batch
    paths = [f"alias-{i:02}.py" for i in range(18)]
    sha = blobs["f00.py"]
    blobs.clear()
    blobs.update(dict.fromkeys(paths, sha))
    diffs.update({path: f"diff for {path}\n+new line\n" for path in paths})
    requests = []

    def responder(prompt):
        files = _response(mod, prompt)
        requests.append([file["path"] for file in files])
        return json.dumps({"files": files})

    cap = mod.CLOSE_BLOBS_PER_WINDOW
    partial = _judge(batch, responder)
    assert partial["remaining"] == [sha] * (len(paths) - cap)
    monkeypatch.setattr(mod, "_review_template_text", lambda _: batch[1])
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    assert "uncovered exact path verdicts" in mod._write_review_receipt(
        state=lock, bulk_coverage=partial["bulk_coverage"])
    assert not list(tmp_path.glob(".reviewed-*.json"))
    complete = _judge(batch, responder)
    assert not complete["remaining"]
    assert requests == [paths[:cap], paths[cap:]]
    monkeypatch.setattr(mod, "_bulk_snapshot", lambda *a, **k: pytest.fail("do not rescan receipt diffs"))
    assert mod._write_review_receipt(state=lock, bulk_coverage=complete["bulk_coverage"]) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    assert json.loads(receipt.read_text())["reviewed_blobs"] == dict.fromkeys(paths, sha)


def test_reuse_requires_the_same_repo_and_diff(batch):
    mod, _, blobs, diffs = batch
    requests = []

    def responder(prompt):
        files = _response(mod, prompt)
        requests.append([file["path"] for file in files])
        return json.dumps({"files": files})

    _judge(batch, responder)
    _judge(batch, responder, repo=Path("/other"))
    diffs["f01.py"] += "-different base\n"
    _judge(batch, responder)
    assert requests == [list(blobs), list(blobs), list(blobs)]


def test_legacy_sha_only_row_cannot_be_promoted_by_a_receipt(batch, tmp_path):
    mod, template, blobs, _ = batch
    sha = blobs["f00.py"]
    blobs["f01.py"] = sha
    mod._record_blob_review(sha, "CLEAN", rules_rev=mod._rules_rev(template))
    receipt = {
        "verdict": "CLEAN", "repo_path": "/tmp", "base_sha": "test-base", "tip_sha": "test-head",
        "reviewed_files": ["f00.py"], "reviewed_blobs": {"f00.py": sha},
    }
    (tmp_path / ".reviewed-tmp-legacy.json").write_text(json.dumps(receipt))

    def responder(prompt):
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == list(blobs)
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert result["calls"] == len(blobs) and not result["remaining"]


def test_deletion_only_requires_an_exact_diff_verdict(batch, monkeypatch, tmp_path):
    mod, template, blobs, diffs = batch
    path = "removed.py"
    blobs.clear()
    blobs[path] = mod.BLOB_DELETED
    diffs[path] = "diff for removed.py\ndeleted file mode 100644\n-line\n"
    monkeypatch.setattr(mod, "_session_push_blobs", lambda *_, **__: ("test-base", {}, [path], set(), []))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    assert "uncovered exact path verdicts" in mod._write_review_receipt(
        state=lock, bulk_coverage=("test-base", "test-head", mod._bulk_rules_rev(template), {}, {}, {}))

    def responder(prompt):
        files = _response(mod, prompt)
        assert [(f["path"], f["blob_sha"]) for f in files] == [(path, mod.BLOB_DELETED)]
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert not result["remaining"]
    assert mod._write_review_receipt(state=lock, bulk_coverage=result["bulk_coverage"]) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    assert json.loads(receipt.read_text())["reviewed_blobs"] == {path: mod.BLOB_DELETED}


@pytest.mark.parametrize("refresh_context", [False, True])
def test_a_concurrent_blocking_write_is_not_replaced_by_a_stale_clean_reply(batch, refresh_context):
    mod, _, blobs, diffs = batch
    target = "f00.py"
    _judge(batch, lambda prompt, **_: json.dumps({"files": _response(mod, prompt)}))
    diffs["f01.py"] += "+different sibling context\n"

    def responder(prompt):
        files = _response(mod, prompt)
        context = json.dumps({f["path"]: (f["blob_sha"], mod._bulk_diff_identity(
            diffs[f["path"]]))
                              for f in files}) if refresh_context else None
        peer = mod._db()
        try:
            with peer:
                peer.execute("UPDATE bulk_path_reviews SET verdict='FINDINGS', findings_json=?, write_id=?,"
                             " batch_context=COALESCE(?,batch_context) WHERE path=? AND blob_sha=?",
                             ('[{"severity":"high","finding_id":"peer-finding"}]', "peer-write", context,
                              target, blobs[target]))
        finally:
            peer.close()
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert target in result["remaining_paths"]
    assert [finding["finding_id"] for finding in result["blocking"]] == ["peer-finding"]
    conn = mod._db()
    try:
        assert conn.execute("SELECT verdict FROM bulk_path_reviews WHERE path=?", (target,)).fetchone()[0] == "FINDINGS"
    finally:
        conn.close()


def test_bulk_receipt_requires_a_known_scope_and_current_clean_verdict(batch, monkeypatch, tmp_path):
    mod, template, blobs, _ = batch
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    checker_spec = importlib.util.spec_from_file_location(
        "live_bulk_receipt_check", SERVER.parent.parent / mod._REVIEW_RECEIPT_CHECK_REL)
    checker = importlib.util.module_from_spec(checker_spec)
    checker_spec.loader.exec_module(checker)
    result = _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))
    assert mod._write_review_receipt(state=lock, bulk_coverage=result["bulk_coverage"]) is None
    receipt_path, = tmp_path.glob(".reviewed-*.json")
    receipt = json.loads(receipt_path.read_text())
    args = ("test-head", "test-base", blobs)
    assert checker.authorises(receipt, *args)
    assert not checker.authorises({**receipt, "review_scope": "unknown"}, *args)
    unscoped = {key: value for key, value in receipt.items() if key != "review_scope"}
    assert not checker.authorises(unscoped, *args)
    assert checker.authorises({key: value for key, value in unscoped.items() if key != "bulk_verdicts"}, *args)
    with mod._db() as db:
        db.execute("UPDATE bulk_path_reviews SET verdict = 'FINDINGS' WHERE path = ?", ("f00.py",))
    assert not checker.authorises(receipt, *args)


def test_a_blocking_reply_survives_a_concurrent_clean_insert(batch, monkeypatch, tmp_path):
    mod, _, blobs, diffs = batch
    target = "f00.py"
    template = batch[1]
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    checker_spec = importlib.util.spec_from_file_location(
        "live_bulk_receipt_check", SERVER.parent.parent / mod._REVIEW_RECEIPT_CHECK_REL)
    checker = importlib.util.module_from_spec(checker_spec)
    checker_spec.loader.exec_module(checker)

    def reviewer(prompt):
        files = _response(mod, prompt)
        finding = next(file for file in files if file["path"] == target)
        peer = _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))
        assert not peer["remaining_paths"]
        assert mod._write_review_receipt(state=lock, bulk_coverage=peer["bulk_coverage"]) is None
        receipt, = tmp_path.glob(".reviewed-*.json")
        assert checker.authorises(json.loads(receipt.read_text()), "test-head", "test-base", blobs)
        finding.update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    result = _judge(batch, reviewer)
    assert result["remaining_paths"] == [target]
    assert [finding["finding_id"] for finding in result["blocking"]] == ["ADV-test-1"]
    receipt, = tmp_path.glob(".reviewed-*.json")
    assert not checker.authorises(json.loads(receipt.read_text()), "test-head", "test-base", blobs)
    reused = _judge(batch, lambda _: pytest.fail("an unchanged known blocker needs no new review"))
    assert reused["blocking"] == result["blocking"]


def test_concurrent_blockers_in_different_sibling_contexts_hold_close(batch):
    mod = batch[0]

    def reviewer(prompt):
        files = _response(mod, prompt)
        assert len(files) > 1

        def peer_reviewer(message, timeout):
            peer_files = _response(mod, message)
            assert len(peer_files) == 1 and peer_files[0]["path"] == files[0]["path"]
            peer_files[0].update(verdict="FINDINGS", findings=[_finding("high", "ADV-peer")])
            return json.dumps({"files": peer_files})

        peer = mod._complete_blob_reviews(Path("/tmp"), batch[1], {"head_sha": "test-head"},
                                         peer_reviewer, cap=1, reviewer_label="peer", bulk=True)
        assert peer["blocking"][0]["finding_id"] == "ADV-peer"
        files[0].update(verdict="FINDINGS", findings=[_finding("high", "ADV-incoming")])
        return json.dumps({"files": files})

    result = _judge(batch, reviewer)
    assert result["write_failed"]
    assert result["blocking"][0]["finding_id"] == "ADV-incoming"
    assert result["unrecorded_blobs"] == {"f00.py": batch[2]["f00.py"]}


@pytest.mark.parametrize("focus_expires", [False, True])
def test_failed_bulk_write_cannot_replace_a_validated_blocker_with_concurrent_clean(batch, monkeypatch, focus_expires):
    mod = batch[0]
    real_connect = sqlite3.connect
    expired = False

    def check_focus(_repo, focus, _deadline):
        if focus and expired:
            raise mod._FocusedReviewRangeChanged("fixture exhausted the focused review deadline")

    monkeypatch.setattr(mod, "_check_focused_review_range", check_focus)

    def reviewer(prompt):
        rows = _response(mod, prompt)
        peer = _judge(batch, lambda payload: json.dumps({"files": _response(mod, payload)}))
        assert not peer["remaining_paths"]

        def fail_writer(database, *args, **kwargs):
            nonlocal expired
            if kwargs.get("timeout", 0) > 0:
                expired = focus_expires
                raise sqlite3.OperationalError("fixture write failure")
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(mod.sqlite3, "connect", fail_writer)
        rows[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": rows})

    result = mod._complete_blob_reviews(
        Path("/tmp"), batch[1], {"head_sha": "test-head", "focused_range": ("test-base", "test-head")},
        lambda prompt, timeout: reviewer(prompt), cap=mod.CLOSE_BLOBS_PER_WINDOW, reviewer_label="test", bulk=True)
    assert result["write_failed"]
    assert result["remaining_paths"] == (sorted(batch[2]) if focus_expires else ["f00.py"])
    assert [finding["finding_id"] for finding in result["blocking"]] == ["ADV-test-1"]
    assert result["unrecorded_blobs"] == {"f00.py": batch[2]["f00.py"]}


def test_a_narrower_re_review_cannot_overrule_a_cross_file_blocker(batch):
    mod = batch[0]

    def original(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    assert _judge(batch, original)["blocking"]
    def narrower(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high", "ADV-test-narrow")])
        return json.dumps({"files": files})

    mod._complete_blob_reviews(
        Path("/tmp"), batch[1], {"head_sha": "test-head", "recheck_blockers": True},
        lambda prompt, timeout: narrower(prompt), cap=1, reviewer_label="test", bulk=True)
    result = mod._complete_blob_reviews(
        Path("/tmp"), batch[1], {"head_sha": "test-head", "recheck_blockers": True},
        lambda prompt, timeout: json.dumps({"files": _response(mod, prompt)}),
        cap=1, reviewer_label="test", bulk=True)
    assert result["blocking"] and result["remaining_paths"] == ["f00.py"]
    assert result["blocking"][0]["finding_id"] == "ADV-test-1"


def test_explicit_re_review_reserves_the_original_sibling_context_before_unrelated_paths(batch):
    mod, template, blobs, diffs = batch
    cap = mod.CLOSE_BLOBS_PER_WINDOW
    original_paths = sorted(blobs)

    def original(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    assert _judge(batch, original)["blocking"]
    for i in range(cap):
        path = f"a-new-{i:02}.py"
        blobs[path] = f"{100 + i:040x}"
        diffs[path] = f"diff for {path}\n+additional line\n"

    def rereview(prompt, timeout):
        files = _response(mod, prompt)
        assert set(original_paths) <= {file["path"] for file in files}
        return json.dumps({"files": files})

    result = mod._complete_blob_reviews(Path("/tmp"), template,
                                       {"head_sha": "test-head", "recheck_blockers": True},
                                       rereview, cap=cap, reviewer_label="test", bulk=True)
    assert not result["blocking"]
    assert result["verdicts"]["f00.py"] == "CLEAN"


def test_unavailable_sibling_patch_cannot_clear_an_exact_blocker(batch, monkeypatch):
    mod = batch[0]

    def original(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    assert _judge(batch, original)["blocking"]
    real_file = mod._bulk_file

    def unavailable(repo, base, head, path, sha, deadline):
        if path == "f01.py":
            raise subprocess.TimeoutExpired("git", 1)
        return real_file(repo, base, head, path, sha, deadline)

    monkeypatch.setattr(mod, "_bulk_file", unavailable)
    with pytest.raises(mod._FocusedReviewRangeChanged, match="scan did not cover every path"):
        mod._complete_blob_reviews(
            Path("/tmp"), batch[1], {"head_sha": "test-head", "recheck_blockers": True},
            lambda *args: pytest.fail("reviewed an incomplete sibling scope"), bulk=True)
    with mod._db() as conn:
        assert conn.execute(
            "SELECT verdict FROM bulk_path_reviews WHERE path='f00.py'").fetchone()["verdict"] == "FINDINGS"


@pytest.mark.parametrize("unwritten", [False, True])
@pytest.mark.parametrize("reverted", [False, True])
def test_replacement_waits_for_an_active_peer_that_owns_a_sibling(batch, monkeypatch, unwritten, reverted):
    mod, template, blobs, _ = batch
    scope = {"f00.py", "f01.py"}
    if not unwritten:
        def original(prompt, timeout):
            files = _response(mod, prompt)
            files[0].update(verdict="FINDINGS", findings=[_finding("high")])
            return json.dumps({"files": files})

        assert mod._complete_blob_reviews(
            Path("/tmp"), template, {"head_sha": "test-head", "force_review": scope},
            original, cap=2, reviewer_label="fixture", bulk=True)["blocking"]
    if reverted:
        del blobs["f01.py"]
    monkeypatch.setattr(mod, "_session_push_blobs",
                        lambda *_, **__: ("test-base", blobs, [], {"f01.py"}, []))
    ctx = {"head_sha": "test-head", "recheck_blockers": True}
    if unwritten:
        ctx["force_review"] = scope.intersection(blobs)
        ctx["unwritten_siblings"] = scope
    held = mod._complete_blob_reviews(
        Path("/tmp"), template, ctx, lambda *_: pytest.fail("reviewed an active peer's sibling"),
        cap=2, reviewer_label="fixture", bulk=True)
    assert "active peer owners: f01.py" in held["oversized"]
    assert held["calls"] == 0 and "f00.py" in held["remaining_paths"]


@pytest.mark.parametrize("batch", [True], indirect=True)
@pytest.mark.parametrize(("selected", "peer_parent", "held"), [
    ("resolution", None, True), ("left", "left", True), ("left", "right", False),
    ("right", "right", True), ("right", "left", False),
])
def test_replacement_respects_the_active_peer_that_resolved_a_merge(
    batch, monkeypatch, tmp_path, selected, peer_parent, held
):
    mod, template, _, _ = batch
    repo = tmp_path / "merge-ownership"
    repo.mkdir()

    def git(*args, check=True):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", *args],
            capture_output=True, text=True, check=check,
        )

    git("init", "-q", "-b", "main")
    sibling = repo / "sibling.py"
    sibling.write_text("value = 1\n")
    git("add", "sibling.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").stdout.strip()
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    git("switch", "-qc", "side")
    sibling.write_text("value = 2\n")
    git("commit", "-qam", "left change", "-m",
        f"FLEET-Session: {'active-peer' if peer_parent == 'left' else 'owner'}")
    git("switch", "-q", "main")
    sibling.write_text("value = 3\n")
    git("commit", "-qam", "right change", "-m",
        f"FLEET-Session: {'active-peer' if peer_parent == 'right' else 'owner'}")
    (repo / "f00.py").write_text("f = 'candidate'\n")
    git("add", "f00.py")
    git("commit", "-qm", "review the candidate", "-m", "FLEET-Session: owner")
    assert git("merge", "side", check=False).returncode == 1
    sibling.write_text({"left": "value = 2\n", "right": "value = 3\n", "resolution": "value = 4\n"}[selected])
    git("add", "sibling.py")
    git("commit", "-qm", "resolve the sibling", "-m",
        f"FLEET-Session: {'active-peer' if selected == 'resolution' else 'owner'}")
    head = git("rev-parse", "HEAD").stdout.strip()
    ctx = {"head_sha": head, "sid": "owner"}
    peers = []
    monkeypatch.setattr(mod, "_live_locks", lambda: peers)

    def blocker(prompt, timeout):
        replies = _response(mod, prompt)
        replies[0].update(verdict="FINDINGS", findings=[_finding("high", evidence="f = 'candidate'")])
        return json.dumps({"files": replies})

    assert mod._complete_blob_reviews(repo, template, ctx, blocker, bulk=True)["blocking"]
    peers.append({"session_id": "active-peer", "repo_path": str(repo)})
    calls = []

    def replacement(prompt, timeout):
        replies = _response(mod, prompt)
        calls.append({reply["path"] for reply in replies})
        return json.dumps({"files": replies})

    result = mod._complete_blob_reviews(repo, template, {**ctx, "recheck_blockers": True}, replacement, bulk=True)
    if held:
        assert calls == [] and "active peer owners: sibling.py" in result["oversized"]
    else:
        assert calls == [{"f00.py", "sibling.py"}] and not result["remaining"]


def test_ordinary_scan_does_not_rebuy_coverage_when_a_sibling_is_unreadable(batch, monkeypatch):
    mod = batch[0]
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    read_file = mod._bulk_file

    def unavailable(repo, base, head, path, sha, deadline):
        if path == "f01.py":
            raise subprocess.TimeoutExpired("git", 1)
        return read_file(repo, base, head, path, sha, deadline)

    monkeypatch.setattr(mod, "_bulk_file", unavailable)
    result = _judge(batch, lambda _: pytest.fail("a missing scan result cannot invalidate paid coverage"))
    assert result["calls"] == 0
    assert {"f00.py", "f01.py"} <= set(result["remaining_paths"])


@pytest.mark.parametrize("rereview", [False, True])
def test_changes_during_bulk_preparation_prevent_dispatch(batch, monkeypatch, tmp_path, rereview):
    mod = batch[0]
    repo = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    real_git, real_file = mod._git_capture, mod._bulk_file

    def git(repo, *args, **kwargs):
        if args and args[0] == "status":
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True)
        return real_git(repo, *args, **kwargs)

    def prepare(repo, base, head, path, sha, deadline):
        (repo / "pending.py").write_text("added while preparing the review\n")
        return real_file(repo, base, head, path, sha, deadline)

    monkeypatch.setattr(mod, "_check_focused_review_range", lambda *_: None)
    monkeypatch.setattr(mod, "_git_capture", git)
    monkeypatch.setattr(mod, "_bulk_file", prepare)
    with pytest.raises(mod._FocusedReviewRangeChanged, match="uncommitted changes before bulk review dispatch"):
        mod._complete_blob_reviews(repo, batch[1], {"head_sha": "test-head", "recheck_blockers": rereview,
                                                    "focused_range": ("test-base", "test-head")},
                                   lambda *_: pytest.fail("reviewer dispatched after an edit"), bulk=True)


def test_the_deadline_bounds_the_snapshot_of_a_range_larger_than_one_batch(batch, monkeypatch, tmp_path):
    mod, template, blobs, diffs = batch
    cap = mod.CLOSE_BLOBS_PER_WINDOW
    for i in range(len(blobs), cap + 2):
        path = f"f{i:02}.py"
        blobs[path] = f"{i + 1:040x}"
        diffs[path] = f"diff for {path}\n+new line\n"
    elapsed = 0
    requests = []
    read_file = mod._bulk_file

    def slow_file(repo, base, head, path, sha, deadline):
        nonlocal elapsed
        result = read_file(repo, base, head, path, sha, deadline)
        elapsed += 1
        return result

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        requests.append([file["path"] for file in files])
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_bulk_file", slow_file)
    _set_review_clock(mod, monkeypatch, lambda: elapsed)
    args = (Path("/tmp"), template, {"head_sha": "test-head"}, reviewer)
    for _ in range(0, len(blobs), cap):
        mod._complete_blob_reviews(*args, cap=cap, budget_s=100, bulk=True)
    assert requests == [list(blobs)[:cap], list(blobs)[cap:]]
    assert len(requests[0]) == cap and requests[1]
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test")
    monkeypatch.setattr(mod, "BLOB_REVIEW_MIN_CALL_S", 1)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *a, **k: pytest.fail("the exact verdicts are already stored"))
    cycle = {"id": 1}
    limited = mod._complete_push_range_blobs({}, cycle, cx={"lines": 1}, require_full=True,
                                            cap=cap, budget_s=8)
    assert "smaller, independently governed batches" in limited.content[0].text
    assert not list(tmp_path.glob(".reviewed-*.json"))
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    started = elapsed
    tight = started + len(blobs) + 2
    assert mod._complete_push_range_blobs({}, cycle, cx={"lines": 1}, require_full=True,
                                          cap=cap, budget_s=tight - elapsed) is None
    reason = mod._write_review_receipt(state=lock, bulk_coverage=cycle["_bulk_coverage"], deadline=tight)
    assert reason and "revalidation exceeded the close window" in reason
    assert not list(tmp_path.glob(".reviewed-*.json"))

    started = elapsed
    deadline = started + 2 * len(blobs) + 4
    assert mod._complete_push_range_blobs({}, cycle, cx={"lines": 1}, require_full=True,
                                          cap=cap, budget_s=deadline - elapsed) is None
    assert mod._write_review_receipt(state=lock, bulk_coverage=cycle["_bulk_coverage"],
                                     deadline=deadline) is None
    assert elapsed - started == 2 * len(blobs)
    assert len(list(tmp_path.glob(".reviewed-*.json"))) == 1


def test_cached_review_refuses_receipt_after_exact_patch_rendering_changes(batch, monkeypatch, tmp_path):
    mod, template, blobs, diffs = batch
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test")
    monkeypatch.setattr(mod, "_range_objects", lambda *a, **k: {
        path: ("100644", "100644", "old", sha) for path, sha in blobs.items()})
    monkeypatch.setattr(mod, "_call_reviewer", lambda *a, **k: pytest.fail("reuse already accepted verdicts"))
    cycle = {"id": 1}
    assert mod._complete_push_range_blobs({}, cycle, cx={"lines": 1}, require_full=True) is None
    diffs["f00.py"] += "+different rendering of the same Git object\n"
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    reason = mod._write_review_receipt(state=lock, bulk_coverage=cycle["_bulk_coverage"])
    assert reason and "Git diff inputs changed" in reason
    assert not list(tmp_path.glob(".reviewed-*.json"))


def test_later_git_timeout_preserves_prepared_candidates(batch, monkeypatch):
    mod, _, blobs, _ = batch
    render = mod._bulk_file
    target = "f04.py"

    def render_with_timeout(repo, base, head, path, sha, deadline):
        if path == target:
            raise subprocess.TimeoutExpired(["git", "diff"], 15)
        return render(repo, base, head, path, sha, deadline)

    monkeypatch.setattr(mod, "_bulk_file", render_with_timeout)

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == [path for path in blobs if path != target]
        return json.dumps({"files": files})

    result = _judge(batch, reviewer)
    assert result["remaining_paths"] == [target]
    assert "Git timed out" in result["oversized"]


def test_staged_patches_take_priority_when_preparation_runs_out(batch, monkeypatch):
    mod, template, blobs, diffs = batch
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    blobs["z-new.py"] = "a" * 40
    diffs["z-new.py"] = "new exact patch\n"
    diffs["f13.py"] += "changed context\n"
    elapsed = [10.0]
    _set_review_clock(mod, monkeypatch, lambda: elapsed[0])
    render = mod._bulk_file
    requests = []

    def near_cutoff(repo, base, head, path, sha, deadline):
        if path == "f13.py":
            elapsed[0] = deadline - 0.01
            raise subprocess.TimeoutExpired(["git", "diff"], 15)
        return render(repo, base, head, path, sha, deadline)

    def reviewer(prompt, **kwargs):
        assert kwargs["timeout"] > 0
        reply = _response(mod, prompt)
        requests.append([file["path"] for file in reply])
        return json.dumps({"files": reply})

    monkeypatch.setattr(mod, "_bulk_file", near_cutoff)
    mod._complete_blob_reviews(Path("/tmp"), template, {"head_sha": "test-head"},
                              reviewer, cap=1, budget_s=30, bulk=True)
    assert requests == [["z-new.py"]]


def test_changing_only_bulk_instructions_invalidates_reviews(batch, monkeypatch):
    mod, _, blobs, _ = batch
    requests = []

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        requests.append([file["path"] for file in files])
        return json.dumps({"files": files})

    assert not _judge(batch, reviewer)["remaining"]
    assert not _judge(batch, reviewer)["remaining"]
    monkeypatch.setattr(mod, "BULK_REVIEW_INSTRUCTIONS", mod.BULK_REVIEW_INSTRUCTIONS + "\nUpdated instruction.")
    assert not _judge(batch, reviewer)["remaining"]
    assert requests == [list(blobs), list(blobs)]


def test_required_group_is_packed_before_optional_entries(batch):
    from fleet_lib.review_patch import pack_review_entries

    optional = ({"path": "a-optional.py"}, 100)
    one = ({"path": "b-required.py"}, 70)
    two = ({"path": "c-required.py"}, 70)
    required = {"b-required.py", "c-required.py"}
    files, refused = pack_review_entries({}, [optional, one, two], 3, 180, required)
    assert [entry["path"] for entry in files] == sorted(required)
    assert not refused
    files, refused = pack_review_entries({}, [optional, one], 3, 180, required)
    assert not files and "lacks required paths: c-required.py" in refused[0]


def test_failed_clean_refresh_cannot_claim_progress_over_another_blocker(batch, monkeypatch):
    mod, template, blobs, _ = batch
    path_a, path_b = tuple(blobs)[:2]

    def judge(paths, responder, **extra):
        return mod._review_bulk(
            Path("/tmp"), "test-base", "test-head", paths, template,
            {"rules_rev": mod._bulk_rules_rev(template), **extra}, responder,
            16, mod.time.monotonic() + 90, "fixture")

    for path in (path_a, path_b):
        def blocker(prompt, **kwargs):
            files = _response(mod, prompt)
            files[0].update(verdict="FINDINGS", findings=[_finding("high", target=path)])
            return json.dumps({"files": files})

        assert judge({path: blobs[path]}, blocker)["blocking"]

    recorded = mod._bulk_recorded_rows
    dispatched = False

    def refresh(*args):
        if dispatched:
            raise sqlite3.OperationalError("post-commit refresh failed")
        return recorded(*args)

    def repair(prompt, **kwargs):
        nonlocal dispatched
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == [path_a]
        dispatched = True
        return json.dumps({"files": files})

    with monkeypatch.context() as failed:
        failed.setattr(mod, "_bulk_recorded_rows", refresh)
        result = judge(blobs, repair, force_review={path_a}, recheck_blockers=True)
    assert result["write_failed"] and not result["durable_progress"] and not result["retry_scope"]
    with sqlite3.connect(mod.LOOP_DB) as conn:
        rows = dict(conn.execute("SELECT path, verdict FROM bulk_path_reviews"))
    assert rows[path_a] == "CLEAN" and rows[path_b] == "FINDINGS"


def test_fresh_range_review_preserves_bulk_blocker_with_wider_sibling_scope(batch):
    mod, template, blobs, diffs = batch
    target = "f00.py"

    def blocker(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    assert _judge(batch, blocker)["remaining_paths"] == [target]
    # The range-level reviewer saw a narrower range than the original batch.
    sibling = "f01.py"
    sibling_blob = blobs.pop(sibling)
    assert mod._invalidate_range_blob_verdicts(
        Path("/tmp"), "test-base", rules_rev=mod._rules_rev(template)) == 0
    blobs[sibling] = sibling_blob
    blocked = _judge(batch, lambda _: pytest.fail("cached paths should not dispatch"))
    assert blocked["remaining_paths"] == [target]

    def reviewer(prompt):
        files = _response(mod, prompt)
        assert {file["path"] for file in files} == set(blobs)
        return json.dumps({"files": files})

    assert not _judge(batch, reviewer, recheck_blockers=True)["remaining"]


def test_explicit_bulk_rereview_reuses_accepted_paths_and_records_the_actual_models(batch, monkeypatch):
    from fleet_lib import codex_reviewer

    mod, template, blobs, diffs = batch
    target = "tests/test_changed.py"
    blobs[target] = blobs.pop("f00.py")
    diffs[target] = diffs.pop("f00.py")

    def initial(prompt):
        files = _response(mod, prompt)
        next(file for file in files if file["path"] == target).update(
            verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    assert _judge(batch, initial)["remaining_paths"] == [target]
    assert _judge(batch, lambda _: pytest.fail("ordinary close must reuse the blocker"))["blocking"]

    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "codex")
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": [target], "files": 1, "lines": 5})
    settings = {}
    monkeypatch.setattr(codex_reviewer, "_setting", lambda name, _env, default="": settings.get(name, default))
    models = []

    def transport(_command, prompt, *, model, timeout, env):
        files = _response(mod, prompt)
        assert {file["path"] for file in files} == set(blobs)
        assert json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])["close_evidence"] == "New measured evidence."
        models.append(model)
        usage = {"prompt_tokens": 100, "completion_tokens": 28}
        if len(models) == 1:
            return '{"verdict":"ABSTAIN","findings":[]}', usage
        settings["CODEX_REVIEWER_MODEL"] = "gpt-6.1-sol"
        return json.dumps({"files": files}), usage

    monkeypatch.setattr(codex_reviewer, "run_isolated_review", transport)
    for _ in range(2):
        cycle = {"id": 1, "outcome_note": "New measured evidence.",
                 "close_note": "x" * mod.BULK_REVIEW_EVIDENCE_BYTES}
        assert mod._review_bulk_gate({}, cycle, require_full=True, budget_s=200, rereview=True) is None
        assert mod._bulk_covered_paths(cycle["_bulk_rows"]) == set(blobs)
    assert models == ["gpt-6.2-sol", "gpt-6.3-astra"]
    with mod._db() as conn:
        assert conn.execute("SELECT reviewer_model FROM adversarial_reviews WHERE cycle_id=1"
                            ).fetchone()[0] == "codex:requested:gpt-6.3-astra"


@pytest.mark.parametrize("rereview", [False, True])
def test_heavy_cycle_cost_route_persists_on_bulk_pending_retry(batch, monkeypatch, rereview):
    from fleet_lib import codex_reviewer

    mod, template, blobs, diffs = batch
    blobs["tests/test_app.py"] = blobs.pop("f00.py")
    diffs["tests/test_app.py"] = diffs.pop("f00.py")
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "codex")
    measured_lines = 25
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": ["app.py", "tests/test_app.py"], "files": 2, "lines": measured_lines})
    monkeypatch.setattr(codex_reviewer, "_setting", lambda _name, _env, default="": default)
    models = []

    def transport(_command, prompt, *, model, timeout, env):
        models.append(model)
        return json.dumps({"files": _response(mod, prompt)}), {}

    monkeypatch.setattr(codex_reviewer, "run_isolated_review", transport)
    assert mod._review_bulk_gate({}, {"id": 1}, require_full=True, budget_s=200) is None
    measured_lines = 3000
    monkeypatch.setattr(mod, "CLOSE_BLOBS_PER_WINDOW", 8)
    cycle = {"id": 1}
    assert mod._review_bulk_gate({}, cycle, require_full=True, budget_s=200, rereview=rereview)
    assert mod._review_bulk_gate({}, {"id": 1}, require_full=True, budget_s=200) is None
    measured_lines = 3000
    monkeypatch.setattr(mod, "CLOSE_BLOBS_PER_WINDOW", 8)
    cycle = {"id": 1}
    assert mod._review_bulk_gate({}, cycle, require_full=True, budget_s=200, rereview=rereview) is None
    assert models == ["gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-astra"]


@pytest.mark.parametrize("obstacle", ["different checkout", "uncommitted changes", "preexisting changes",
                                      "newly modified", "newly staged", "reset to base", "missing checkout"])
@pytest.mark.parametrize("rereview", [False, True])
def test_pending_bulk_review_validates_the_checkout_again(batch, monkeypatch, tmp_path, obstacle, rereview):
    mod = batch[0]
    repo = tmp_path / "reviewed"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    peer = tmp_path / "peer"
    subprocess.run(["git", "init", "-q", str(peer)], check=True)
    monkeypatch.setattr(mod, "_git_capture", lambda repo, *args, **kwargs: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout)
    if obstacle in {"uncommitted changes", "reset to base"}:
        (repo / "pending.py").write_text("value = 1\n")
    snapshot = {}
    if obstacle in {"preexisting changes", "newly modified", "newly staged"}:
        pending = repo / "pending.py"
        pending.write_text("value = 1\n")
        snapshot[pending.name] = mod._file_hash(pending)
        if obstacle == "newly staged":
            subprocess.run(["git", "-C", str(repo), "add", pending.name], check=True)
        if obstacle == "newly modified":
            pending.write_text("value = 2\n")
    locked_path = tmp_path / "unavailable" if obstacle == "missing checkout" else repo
    lock = {"repo_path": str(locked_path), "dirty_at_start": snapshot}
    focused = None if obstacle == "missing checkout" else ("base", "base" if obstacle == "reset to base" else "tip")
    cycle = {"id": 1, "_focused_review_range": focused,
             "_review_caller_repo": peer if obstacle == "different checkout" else repo}
    monkeypatch.setattr(mod, "_complete_push_range_blobs",
                        lambda *a, **k: pytest.fail("an invalid checkout cannot dispatch a review"))
    block = mod._review_bulk_gate(lock, cycle, require_full=True, budget_s=200, rereview=rereview)
    assert block.is_error
    expected = {"different checkout": "different checkout", "missing checkout": "could not be verified"}
    assert expected.get(obstacle, "uncommitted changes") in block.content[0].text
    if obstacle in {"preexisting changes", "newly modified", "newly staged"}:
        detail = "recorded at cycle start" if obstacle == "preexisting changes" else "outside the verified opening state"
        assert detail in block.content[0].text


def test_mandatory_bulk_close_refuses_if_checkout_disappears_after_validation(batch, monkeypatch, tmp_path):
    mod = batch[0]
    repo = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    resolutions = iter([repo])
    monkeypatch.setattr(mod, "_lock_repo", lambda _: next(resolutions, None))
    monkeypatch.setattr(mod, "_git_capture", lambda repo, *args, **kwargs: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout)
    cycle = {"id": 1, "_focused_review_range": ("base", "tip"), "_review_caller_repo": repo}
    block = mod._review_bulk_gate({}, cycle, require_full=True, budget_s=200)
    assert block.is_error and "no exact range coverage" in block.content[0].text
    assert not list(tmp_path.glob(".reviewed-*.json"))


def test_an_unrecorded_blocker_refuses_retry_even_with_cached_coverage(batch, monkeypatch, tmp_path):
    mod, _, blobs, _ = batch
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_lock_repo", lambda _: tmp_path)
    monkeypatch.setattr(mod, "_complete_push_range_blobs",
                        lambda *a, **k: pytest.fail("cached coverage cannot overrule the blocker"))
    lock = {"close_refused": {"cycle_id": 1, "unrecorded_blobs": {"f00.py": blobs["f00.py"]}}}
    cycle = {"id": 1, "_focused_review_range": ("test-base", "test-head")}
    block = mod._review_bulk_gate(lock, cycle, require_full=True, budget_s=200)
    assert block.is_error and "content is still present" in block.content[0].text


def test_explicit_rereview_can_recover_an_unrecorded_blocker_without_changing_the_blob(batch, monkeypatch):
    mod, template, blobs, _ = batch
    repo = Path("/tmp")
    real_connect = sqlite3.connect

    def blocking_reviewer(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])

        def fail_writer(database, *args, **kwargs):
            if kwargs.get("timeout", 0) > 0:
                raise sqlite3.OperationalError("fixture writer temporarily failed")
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(mod.sqlite3, "connect", fail_writer)
        return json.dumps({"files": files})

    failed = _judge(batch, blocking_reviewer)
    monkeypatch.setattr(mod.sqlite3, "connect", real_connect)
    assert failed["unrecorded_blobs"] == {"f00.py": blobs["f00.py"]}
    monkeypatch.setattr(mod, "_write_lock", lambda *_: None)
    monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_focused_review_range", lambda *a: None)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": ["app.py"], "files": 1, "lines": 5})
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda *_: "fixture")
    lock = {"task_id": "recovery"}
    mod._mark_close_refused(1, "BULK_BLOCKER_WRITE_FAILED", json.dumps(failed["blocking"]), lock,
                           unrecorded_blobs=failed["unrecorded_blobs"],
                           unrecorded_context=failed["unrecorded_context"])
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    calls = []

    def reviewer(prompt, **kwargs):
        files = _response(mod, prompt)
        calls.append({file["path"] for file in files})
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    cycle = {"id": 1, "_focused_review_range": ("test-base", "test-head")}
    assert mod._review_bulk_gate(lock, dict(cycle), require_full=True, budget_s=200).is_error
    with monkeypatch.context() as cap:
        cap.setattr(mod, "CLOSE_BLOBS_PER_WINDOW", 1)
        assert mod._review_bulk_gate(lock, dict(cycle), require_full=True, budget_s=200, rereview=True)
    assert not calls and lock["close_refused"]["unrecorded_blobs"] == {"f00.py": blobs["f00.py"]}

    assert mod._review_bulk_gate(lock, dict(cycle), require_full=True, budget_s=200, rereview=True) is None
    assert calls == [set(blobs)]
    assert "close_refused" not in lock



@pytest.mark.parametrize(("continuing_blocker", "independent_path", "variant"), [
    (False, False, None), (True, False, None), (False, True, None), (False, True, "obsolete"),
    (False, True, "mixed"), (False, False, "failed rewrite"), (False, False, "scope changed"),
    (True, False, "aggregate failed"), (True, False, "replacement moved"), (True, False, "scope expanded"),
    (True, False, "marker interrupted"),
    (False, False, "reverted sibling"), (False, False, "peer hold"), (False, False, "prior-version"),
])
def test_unrecorded_blocking_batches_can_be_recovered_independently_under_the_byte_limit(
    batch, monkeypatch, continuing_blocker, independent_path, variant
):
    mod, template, blobs, diffs = batch
    repo = Path("/tmp")
    paths = ["f00.py", "f01.py", "f02.py"]
    for path in paths:
        diffs[path] += "+" + "x" * 400 + "\n"
    if variant == "reverted sibling":
        for path in set(blobs) - set(paths):
            blobs.pop(path)
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    connect = sqlite3.connect
    lock = {"task_id": "recovery"}
    monkeypatch.setattr(mod, "_write_lock", lambda *_: None)
    monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_focused_review_range", lambda *a: None)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": ["app.py"], "files": 1, "lines": 5})
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda *_: "fixture")
    expected_groups = [paths[:2], paths[1:]]

    def fail_writer(database, *args, **kwargs):
        if kwargs.get("timeout", 0) > 0:
            raise sqlite3.OperationalError("fixture writer temporarily failed")
        return connect(database, *args, **kwargs)

    for scope in expected_groups:
        with monkeypatch.context() as failed_write:
            def block_and_fail(prompt, timeout):
                replies = _response(mod, prompt)
                replies[0].update(verdict="FINDINGS", findings=[_finding("high", target=scope[0])])
                failed_write.setattr(mod.sqlite3, "connect", fail_writer)
                return json.dumps({"files": replies})

            failed = mod._complete_blob_reviews(repo, template, {"head_sha": "test-head", "force_review": set(scope)},
                                                block_and_fail, cap=2, reviewer_label="test:reviewer", bulk=True)
        assert failed["unrecorded_blobs"] == {scope[0]: blobs[scope[0]]}
        mod._mark_close_refused(1, "BULK_BLOCKER_WRITE_FAILED", json.dumps(failed["blocking"]), lock,
                                unrecorded_blobs=failed["unrecorded_blobs"],
                                unrecorded_context=failed["unrecorded_context"])

    if variant == "mixed":
        def durable_blocker(prompt, timeout):
            replies = _response(mod, prompt)
            replies[0].update(verdict="FINDINGS", findings=[_finding("high", target="f03.py")])
            return json.dumps({"files": replies})

        judged = mod._complete_blob_reviews(
            repo, template, {"head_sha": "test-head", "force_review": {"f03.py", "f04.py"}},
            durable_blocker, cap=2, reviewer_label="fixture", bulk=True)
        assert judged["verdicts"]["f03.py"] == "FINDINGS"

    sizes = {path: mod._bulk_file(repo, "test-base", "test-head", path, blobs[path], time.monotonic() + 10)[1]
             for path in paths}
    byte_limit = max(sum(sizes[p] for p in group) for group in expected_groups) + 150
    assert byte_limit < sum(sizes.values())
    monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", byte_limit)
    calls = []

    def reviewer(prompt, **kwargs):
        replies = _response(mod, prompt)
        if variant == "reverted sibling" and calls:
            material = json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])
            assert material["unchanged_original_siblings"] == {paths[2]: "absent at both revisions"}
        calls.append([file["path"] for file in replies])
        if continuing_blocker and len(calls) == 1:
            replies[1].update(verdict="FINDINGS", findings=[
                _finding("high", target=paths[1], evidence=f"diff for {paths[1]}")
            ])
        return json.dumps({"files": replies})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    with mod._db() as writer:
        writer.execute(
            "INSERT INTO loop_cycles (id, task_id, cycle_num, completeness, quality, progress, composite, "
            "decision, outcome_note) VALUES (1, 'recovery', 1, 0, 0, 0, 0, 'LOOP', 'prior review note')"
        )
    mod._record_review(1, "bulk", "fixture", "FINDINGS", "[]", "original review")
    monkeypatch.setattr(mod, "_verify_lock_for_task", lambda *_: (lock, None))
    monkeypatch.setattr(mod, "_read_lock", lambda _: lock)
    monkeypatch.setattr(mod, "_session_repo_path", lambda _: repo)
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=("test-base", "test-head")))
    if independent_path:
        blobs["z-uncovered.py"] = "f" * 40
        diffs["z-uncovered.py"] = "diff for z-uncovered.py\n+independent\n"
    args = {"task_id": "recovery", "note": "New evidence for both original blocking batches."}
    if variant == "peer hold":
        with monkeypatch.context() as active_peer:
            active_peer.setattr(mod, "_session_push_blobs", lambda *_a, **_k:
                                ("test-base", blobs, [], {paths[1]}, [paths[1]]))
            held = mod._rereview_change(args)
            assert "active peer owners" in held.content[0].text
        assert not calls
        with mod._db() as reader:
            assert reader.execute("SELECT outcome_note FROM loop_cycles WHERE id=1").fetchone()[0] == "prior review note"
        assert mod._rereview_change(args).is_error
        assert calls == [expected_groups[0]]
        assert "passed bulk re-review" in mod._rereview_change(args).content[0].text
        assert calls == expected_groups
        return
    if variant == "prior-version":
        path = paths[0]
        original_blob, original_diff = blobs[path], diffs[path]
        blobs[path], diffs[path] = "a" * 40, original_diff + "+second blocked version\n"
        with monkeypatch.context() as outage:
            def block_new_version(prompt, timeout):
                replies = _response(mod, prompt)
                replies[0].update(verdict="FINDINGS", findings=[_finding("high", "second-version")])
                outage.setattr(mod.sqlite3, "connect", fail_writer)
                return json.dumps({"files": replies})

            failed = mod._complete_blob_reviews(
                repo, template, {"head_sha": "test-head", "force_review": {path, paths[2]}},
                block_new_version, cap=2, reviewer_label="fixture", bulk=True)
        assert failed["unrecorded_blobs"] == {path: "a" * 40}
        mod._mark_close_refused(1, "BULK_BLOCKER_WRITE_FAILED", json.dumps(failed["blocking"]), lock,
                                unrecorded_blobs=failed["unrecorded_blobs"],
                                unrecorded_context=failed["unrecorded_context"])
        marker = lock["close_refused"]
        assert marker["unrecorded_history"][path] == {original_blob: [paths[:2]]}
        assert marker["unrecorded_context"][path] == [[path, paths[2]]]

        blobs[path], diffs[path] = original_blob, original_diff
        replay = {"id": 1, "_focused_review_range": ("test-base", "test-head")}
        held = mod._review_bulk_gate(lock, replay, require_full=True, budget_s=10)
        assert "blocking reply could not be written" in held.content[0].text and not calls
        assert "original blocking batches remain" in mod._rereview_change(args).content[0].text
        assert calls == [paths[:2]]
        assert path not in lock["close_refused"].get("unrecorded_history", {})
        assert lock["close_refused"]["unrecorded_blobs"][path] == "a" * 40
        assert "passed bulk re-review" in mod._rereview_change(args).content[0].text
        blobs[path], diffs[path] = "a" * 40, original_diff + "+second blocked version\n"
        held = mod._review_bulk_gate(lock, replay, require_full=True, budget_s=10)
        assert "blocking reply could not be written" in held.content[0].text
        return

    if variant == "obsolete":
        original_blob, original_diff = blobs[paths[0]], diffs[paths[0]]
        blobs[paths[0]] = "a" * 40
        diffs[paths[0]] += "+fix the first original blocker\n"
        assert "Cannot close yet" in mod._rereview_change(args).content[0].text
        marker = lock["close_refused"]
        assert marker["unrecorded_blobs"] == {paths[0]: original_blob}
        changed_blob, changed_diff = blobs[paths[0]], diffs[paths[0]]
        blobs[paths[0]], diffs[paths[0]] = original_blob, original_diff
        replay = {"id": 1, "_focused_review_range": ("test-base", "test-head")}
        held = mod._review_bulk_gate(lock, replay, require_full=True, budget_s=10)
        assert "blocking reply could not be written" in held.content[0].text
        assert lock["close_refused"]["unrecorded_blobs"] == {paths[0]: original_blob}
        blobs[paths[0]], diffs[paths[0]] = changed_blob, changed_diff
        pending = set(marker["bulk_continuation"]["remaining"])
        assert {paths[0], "z-uncovered.py"} <= pending
        assert calls == [expected_groups[1]]
        remaining = pending
        for _ in range(len(pending)):
            result = mod._rereview_change(args)
            if "passed bulk re-review" in result.content[0].text:
                break
            following = set(lock["close_refused"]["bulk_continuation"]["remaining"])
            assert following < remaining
            remaining = following
        else:
            pytest.fail("persisted review batches did not converge")
        assert {path for group in calls[1:] for path in group} == pending
        return
    if variant == "mixed":
        assert "blocking finding" in mod._rereview_change(args).content[0].text
        assert "blocking finding" in mod._rereview_change(args).content[0].text
        resume = lock["close_refused"]["bulk_continuation"]
        assert list(resume["blockers"]) == ["f03.py"]
        assert "Cannot close yet" in mod._rereview_change(args).content[0].text
        assert "passed bulk re-review" in mod._rereview_change(args).content[0].text
        assert calls == [*expected_groups, ["f03.py", "f04.py"], ["z-uncovered.py"]]
        return
    if variant == "failed rewrite":
        with monkeypatch.context() as unavailable:
            def fail_next_writer(database, *args, **kwargs):
                if kwargs.get("timeout", 0) > 0:
                    unavailable.setattr(mod.sqlite3, "connect", connect)
                    raise sqlite3.OperationalError("fixture rejected the new blocking transaction")
                return connect(database, *args, **kwargs)

            def block_and_fail_again(prompt, **kwargs):
                replies = _response(mod, prompt)
                calls.append([file["path"] for file in replies])
                replies[0].update(verdict="FINDINGS", findings=[_finding("high", "fresh-blocker")])
                unavailable.setattr(mod.sqlite3, "connect", fail_next_writer)
                return json.dumps({"files": replies})

            unavailable.setattr(mod, "_call_reviewer", block_and_fail_again)
            assert "fresh-blocker" in mod._rereview_change(args).content[0].text
        assert "bulk_continuation" not in lock["close_refused"]
        assert "note is unchanged" in mod._rereview_change(args).content[0].text
        assert calls == [expected_groups[0]]
        fresh = {**args, "note": "New test evidence addresses the fresh blocker as well."}
        assert mod._rereview_change(fresh).is_error
        assert "passed bulk re-review" in mod._rereview_change(fresh).content[0].text
        assert calls == [expected_groups[0], *expected_groups]
        return
    if variant == "marker interrupted":
        persisted = json.loads(json.dumps(lock))

        def write_marker(state, _):
            nonlocal persisted
            persisted = json.loads(json.dumps(state))

        def interrupt_marker(*_args, **_kwargs):
            raise OSError("replacement marker write interrupted")

        with monkeypatch.context() as outage:
            outage.setattr(mod, "_write_lock", write_marker)
            outage.setattr(mod, "_mark_close_refused", interrupt_marker)
            with pytest.raises(OSError, match="replacement marker write interrupted"):
                mod._rereview_change(args)
        assert persisted["close_refused"]["unrecorded_blobs"] == {path: blobs[path] for path in paths[:2]}
        assert calls == [expected_groups[0]]
        return
    if variant == "aggregate failed":
        def fail_aggregate(*args, **kwargs):
            raise sqlite3.OperationalError("aggregate review unavailable")

        with monkeypatch.context() as unavailable:
            unavailable.setattr(mod, "_record_review", fail_aggregate)
            with pytest.raises(sqlite3.OperationalError, match="aggregate review unavailable"):
                mod._rereview_change(args)
        assert "bulk_continuation" not in lock["close_refused"]
        assert lock["close_refused"]["unrecorded_blobs"] == {paths[1]: blobs[paths[1]]}
        assert "note is unchanged" in mod._rereview_change(args).content[0].text
        assert calls == [expected_groups[0]]
        return

    if variant == "reverted sibling":
        assert mod._rereview_change(args).is_error
        blobs.pop(paths[2])
        fixed = {**args, "note": "The original sibling was reverted to the base."}
        with monkeypatch.context() as interrupted:
            def fail_refresh(*_args, **_kwargs):
                raise sqlite3.OperationalError("refresh failed after the write failed")

            def fail_next_write(database, *args, **kwargs):
                if kwargs.get("timeout", 0) > 0:
                    interrupted.setattr(mod.sqlite3, "connect", connect)
                return fail_writer(database, *args, **kwargs)

            def block_and_interrupt(prompt, **kwargs):
                replies = json.loads(reviewer(prompt, **kwargs))["files"]
                replies[0].update(verdict="FINDINGS", findings=[_finding("high", "still-blocked")])
                interrupted.setattr(mod.sqlite3, "connect", fail_next_write)
                interrupted.setattr(mod, "_bulk_recorded_rows", fail_refresh)
                return json.dumps({"files": replies})

            interrupted.setattr(mod, "_call_reviewer", block_and_interrupt)
            assert "still-blocked" in mod._rereview_change(fixed).content[0].text
        assert lock["close_refused"]["unrecorded_context"][paths[1]] == [paths[1:]]
        fresh = {**args, "note": "Fresh evidence after the failed refresh retains both siblings."}
        assert "passed bulk re-review" in mod._rereview_change(fresh).content[0].text
        assert calls == [expected_groups[0], [paths[1]], [paths[1]]]
        return

    first = mod._rereview_change(args)
    if variant == "scope changed":
        assert lock["close_refused"]["bulk_continuation"]["unwritten"]["blobs"] == {paths[1]: blobs[paths[1]]}
        with mod._db() as conn:
            conn.execute("UPDATE bulk_path_reviews SET verdict='FINDINGS', findings_json=?, write_id=? WHERE path=?",
                         (json.dumps([_finding("high", target="f03.py")]), "independent-blocker", "f03.py"))
        for _ in range(2):
            assert "outstanding exact blocker verdicts changed" in mod._rereview_change(args).content[0].text
        assert calls == [expected_groups[0]]
        return

    assert lock["close_refused"]["unrecorded_blobs"] == {paths[1]: blobs[paths[1]]}
    if not continuing_blocker:
        original_sibling = blobs[paths[2]]
        with monkeypatch.context() as moved:
            moved.setitem(blobs, paths[2], "a" * 40)
            moved.setattr(mod, "_focused_review_gate",
                          lambda _, cycle: cycle.update(_focused_review_range=("test-base", "new-sibling-tip")))
            assert "the tested range changed" in mod._rereview_change(args).content[0].text
            assert calls == [expected_groups[0]]
        assert blobs[paths[2]] == original_sibling
        with monkeypatch.context() as removed:
            removed.delitem(blobs, paths[2])
            actual_capture = mod._git_capture

            def omitted_changed_path(repo, *git_args, **kwargs):
                if git_args[:2] == ("--literal-pathspecs", "ls-tree"):
                    return git_args[3]  # distinct objects at base and tip
                return actual_capture(repo, *git_args, **kwargs)

            removed.setattr(mod, "_git_capture", omitted_changed_path)
            refused = mod._rereview_change({**args, "note": "A sibling was removed from the prepared range."})
            assert "Cannot close yet" in refused.content[0].text
            assert calls == [expected_groups[0]]
    if continuing_blocker:
        assert "blocking finding" in first.content[0].text
        assert "bulk_continuation" not in lock["close_refused"]
        assert "note is unchanged" in mod._rereview_change(args).content[0].text
        assert calls == [expected_groups[0]]
        args = {**args, "note": "Additional evidence addresses the newly recorded blocker."}
        if variant in {"replacement moved", "scope expanded"}:
            def timeout(*args, **kwargs):
                raise mod.CodexReviewTimeout("fixture timed out in the admitted replacement batch")

            if variant == "replacement moved":
                with monkeypatch.context() as unavailable:
                    unavailable.setattr(mod, "_call_reviewer", timeout)
                    assert "blocking finding" in mod._rereview_change(args).content[0].text
            prior_snapshot = mod._bulk_snapshot
            scans = 0

            def changing_snapshot(*args, **kwargs):
                nonlocal scans
                scans += 1
                if scans == 2:
                    with mod._db() as conn:
                        if variant == "replacement moved":
                            conn.execute("UPDATE bulk_path_reviews SET write_id=? WHERE path=?",
                                         ("concurrent-blocker", paths[1]))
                        else:
                            row = conn.execute("SELECT batch_context FROM bulk_path_reviews WHERE path=?",
                                               (paths[1],)).fetchone()
                            context = json.loads(row[0])
                            sibling = "f03.py"
                            context[sibling] = [blobs[sibling], mod._bulk_diff_identity(diffs[sibling])]
                            conn.execute("UPDATE bulk_path_reviews SET batch_context=?, write_id=? WHERE path=?",
                                         (json.dumps(context), "expanded-scope", paths[1]))
                return prior_snapshot(*args, **kwargs)

            with monkeypatch.context() as changing:
                changing.setattr(mod, "_bulk_snapshot", changing_snapshot)
                refused = mod._rereview_change(args)
            if variant == "replacement moved":
                assert "outstanding exact blocker verdicts changed" in refused.content[0].text
            else:
                assert "blocking finding" in refused.content[0].text
            assert scans == 2 and calls == [expected_groups[0]]
            return

        assert mod._rereview_change(args).is_error
        assert lock["close_refused"]["unrecorded_blobs"] == {paths[1]: blobs[paths[1]]}
    elif independent_path:
        assert "Cannot close yet" in first.content[0].text
    else:
        assert first.is_error
    expected = [expected_groups[0], *expected_groups] if continuing_blocker else expected_groups
    if independent_path:
        assert "Cannot close yet" in mod._rereview_change(args).content[0].text
        assert lock["close_refused"]["bulk_continuation"]["remaining"] == ["z-uncovered.py"]
        expected = [*expected, ["z-uncovered.py"]]
    assert "passed bulk re-review" in mod._rereview_change(args).content[0].text
    assert calls == expected
    assert "close_refused" not in lock



@pytest.mark.parametrize("change", ["within budget", "oversized", "aggregate limit", "reverted", "failed persistence"])
def test_rereview_preserves_durable_blocker_scope_when_sibling_is_independently_clean(batch, monkeypatch, change):
    mod, template, blobs, diffs = batch
    repo = Path("/tmp")
    scope = {"f00.py", "f01.py"}
    if change == "aggregate limit":
        diffs["f00.py"] += "+" + "a" * 1200 + "\n"

    def blocking(prompt, timeout):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    def judge(review, **options):
        return mod._complete_blob_reviews(repo, template, {"head_sha": "test-head", **options},
                                          review, cap=2, reviewer_label="fixture", bulk=True)

    first = judge(blocking, force_review=scope)
    assert first["verdicts"]["f00.py"] == "FINDINGS"
    blobs["f01.py"] = "a" * 40
    diffs["f01.py"] += "+independent change\n"

    def independently_clean(prompt, timeout):
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == ["f01.py"]
        return json.dumps({"files": files})

    cached = judge(independently_clean, force_review={"f01.py"})
    assert cached["verdicts"]["f01.py"] == "CLEAN"
    assert cached["verdicts"]["f00.py"] == "FINDINGS"

    def replacement(prompt, timeout):
        files = _response(mod, prompt)
        assert {file["path"] for file in files} == scope
        return json.dumps({"files": files})

    if change == "failed persistence":
        blobs.pop("f01.py")
        connect = sqlite3.connect
        with monkeypatch.context() as fault:
            def new_blocker(prompt, timeout):
                material = json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])
                assert "f01.py" in material["unchanged_original_siblings"]
                files = _response(mod, prompt)
                files[0].update(verdict="FINDINGS", findings=[_finding("high", "unwritten-after-revert")])

                def refuse_writer(database, *args, **kwargs):
                    if kwargs.get("timeout", 0) > 0:
                        raise sqlite3.OperationalError("fixture cannot store the replacement blocker")
                    return connect(database, *args, **kwargs)

                fault.setattr(mod.sqlite3, "connect", refuse_writer)
                return json.dumps({"files": files})

            failed = judge(new_blocker, recheck_blockers=True)
        assert failed["unrecorded_context"] == {"f00.py": ["f00.py", "f01.py"]}
        lock = {"task_id": "recovery"}
        mod._mark_close_refused(1, "BULK_BLOCKER_WRITE_FAILED", json.dumps(failed["blocking"]), lock,
                                unrecorded_blobs=failed["unrecorded_blobs"],
                                unrecorded_context=failed["unrecorded_context"])
        blobs["f01.py"] = "b" * 40
        monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
        monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_write_lock", lambda *_: None)
        seen = []

        def capture(_lock, cycle, **kwargs):
            seen.append(cycle["_force_bulk_review"])
            return mod.CallToolResult(content=[mod.TextContent(type="text", text="fixture")])

        monkeypatch.setattr(mod, "_complete_push_range_blobs", capture)
        cycle = {"id": 1, "_focused_review_range": ("test-base", "test-head"), "_review_complexity": {}}
        mod._review_bulk_gate(lock, cycle, require_full=True, budget_s=20, rereview=True)
        assert seen == [{"f00.py", "f01.py"}]
        return

    if change == "reverted":
        blobs.pop("f01.py")

        def with_reverted_sibling(prompt, timeout):
            material = json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])
            assert material["unchanged_original_siblings"] == {"f01.py": "absent at both revisions"}
            files = _response(mod, prompt)
            assert [file["path"] for file in files] == ["f00.py"]
            return json.dumps({"files": files})

        resolved = judge(with_reverted_sibling, recheck_blockers=True)
        assert "f00.py" not in resolved["remaining_paths"] and resolved["calls"] == 1
    elif change in {"oversized", "aggregate limit"}:
        if change == "aggregate limit":
            diffs["f01.py"] += "+" + "b" * 1200 + "\n"
        else:
            diffs["f01.py"] += "+" + "x" * 4096 + "\n"
        monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", 2048)
        held = judge(lambda *_a, **_k: pytest.fail("partial context incurred a paid review"), recheck_blockers=True)
        assert held["remaining_paths"][0] == "f00.py" and held["calls"] == 0
        assert "2048-byte batch limit" in held["oversized"]
        assert "rerun focused tests and retry the complete group" in held["oversized"]
    else:
        resolved = judge(replacement, recheck_blockers=True)
        assert not scope.intersection(resolved["remaining_paths"])


@pytest.mark.parametrize(("overlap", "uncovered", "retry"), [
    (True, False, None), (False, False, "blocked timeout"),
    (False, False, "first timeout"), (False, False, "exhausted first deadline"),
    (False, False, "evidence commit exhausts deadline"), (False, False, "individual file limit"),
    (False, True, None), (False, True, "pending timeout"),
    (False, True, "coverage moved"), (False, True, "all fixed"),
    (False, False, "concurrent blocker"), (False, True, "scan limited"),
])
def test_rereview_resumes_durable_blocker_contexts_with_the_same_evidence(batch, monkeypatch, overlap, uncovered,
                                                                         retry):
    mod, template, blobs, diffs = batch
    repo = Path("/tmp")
    paths = ["f00.py", "f01.py", "f02.py"] if overlap else ["f00.py", "f01.py", "f02.py", "f03.py"]
    for path in paths:
        diffs[path] += "+" + "x" * 400 + "\n"
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    scopes = [paths[:2], paths[-2:]]
    for scope in scopes:
        def blocking(prompt, timeout):
            replies = _response(mod, prompt)
            path = scope[0]
            replies[0].update(verdict="FINDINGS", findings=[
                _finding("high", finding_id=f"fixture-{path}", target=path, evidence=f"diff for {path}")
            ])
            return json.dumps({"files": replies})

        judged = mod._complete_blob_reviews(repo, template, {"head_sha": "test-head", "force_review": set(scope)},
                                            blocking, cap=2, reviewer_label="fixture", bulk=True)
        assert judged["verdicts"][scope[0]] == "FINDINGS" and not judged["write_failed"]

    sizes = [mod._bulk_file(repo, "test-base", "test-head", path, blobs[path], time.monotonic() + 10)[1]
             for path in paths]
    byte_limit = max(sum(sizes[:2]), sum(sizes[-2:])) + 150
    assert byte_limit < sum(sizes)
    monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", byte_limit)
    lock = {"task_id": "recovery"}
    monkeypatch.setattr(mod, "_verify_lock_for_task", lambda *_: (lock, None))
    monkeypatch.setattr(mod, "_read_lock", lambda _: lock)
    monkeypatch.setattr(mod, "_session_repo_path", lambda _: repo)
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=("test-base", "test-head")))
    monkeypatch.setattr(mod, "_write_lock", lambda *_: None)
    monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_focused_review_range", lambda *a: None)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": ["app.py"], "files": 1, "lines": 5})
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda *_: "fixture")
    with mod._db() as writer:
        writer.execute(
            "INSERT INTO loop_cycles (id, task_id, cycle_num, completeness, quality, progress, composite, "
            "decision, outcome_note) VALUES (1, 'recovery', 1, 0, 0, 0, 0, 'LOOP', 'prior review note')"
        )
    mod._record_review(1, "bulk", "fixture", "FINDINGS", "[]", "original review")
    calls = []

    def reviewer(prompt, **kwargs):
        replies = _response(mod, prompt)
        calls.append([file["path"] for file in replies])
        if retry == "concurrent blocker" and len(calls) == 1:
            with mod._db() as conn:
                conn.execute("UPDATE bulk_path_reviews SET write_id=? WHERE path=?",
                             ("concurrent-blocker", scopes[1][0]))
        return json.dumps({"files": replies})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    if uncovered:
        blobs["z-uncovered.py"] = "f" * 40
        diffs["z-uncovered.py"] = "diff for z-uncovered.py\n+independent\n"
    args = {"task_id": "recovery", "note": "Corrected both original review findings."}
    if retry == "individual file limit":
        original = diffs["f01.py"]
        with monkeypatch.context() as oversized:
            oversized.setitem(diffs, "f01.py", original + "+" + "x" * 1200 + "\n")
            oversized.setattr(mod, "BULK_REVIEW_FILE_BYTES", 800)
            refused = mod._rereview_change(args).content[0].text
        assert "No review was sent" in refused
        assert "'f01.py' exceeds the individual file limit of 800 bytes" in refused
        assert "Reduce the replacement patch" in refused and "rerun focused tests" in refused
        assert calls == []
    if retry == "all fixed":
        for index, scope in enumerate(scopes, 1):
            path = scope[0]
            blobs[path] = f"{index + 32:040x}"
            diffs[path] += "+fixed original blocker\n"
        response = mod._rereview_change(args)
        assert "Cannot close yet" in response.content[0].text
        pending = set(lock["close_refused"]["bulk_continuation"]["remaining"])
        assert pending and len(calls) == 1
        for _ in range(len(pending)):
            response = mod._rereview_change(args)
            if "passed bulk re-review" in response.content[0].text:
                break
            following = set(lock["close_refused"]["bulk_continuation"]["remaining"])
            assert following < pending
            pending = following
        else:
            pytest.fail("changing every original blocker did not permit continued exact review")
        assert "close_refused" not in lock
        return

    def timeout(*args, **kwargs):
        raise mod.CodexReviewTimeout("fixture transport timed out before a verdict")

    if retry in {"first timeout", "exhausted first deadline", "evidence commit exhausts deadline"}:
        with monkeypatch.context() as transport:
            if retry == "evidence commit exhausts deadline":
                clock = [mod.time.monotonic()]
                transport.setattr(mod.time, "monotonic", lambda: clock[0])
                connect = mod._db
                writing_note = False

                def trace(sql):
                    nonlocal writing_note
                    if sql.startswith("UPDATE loop_cycles SET outcome_note"):
                        writing_note = True
                    if sql == "COMMIT" and writing_note:
                        clock[0] += mod.CLOSE_TOTAL_BUDGET_S + 1
                        writing_note = False

                def traced_database():
                    connection = connect()
                    connection.set_trace_callback(trace)
                    return connection

                transport.setattr(mod, "_db", traced_database)
            elif retry == "exhausted first deadline":
                clock = [mod.time.monotonic()]
                transport.setattr(mod.time, "monotonic", lambda: clock[0])

                def exhaust(*args, **kwargs):
                    clock[0] += mod.CLOSE_TOTAL_BUDGET_S + 1
                    return timeout(*args, **kwargs)

                transport.setattr(mod, "_call_reviewer", exhaust)
            else:
                transport.setattr(mod, "_call_reviewer", timeout)
            timed_out = mod._rereview_change(args)
        assert "blocking finding" in timed_out.content[0].text
        first_scope = lock["close_refused"]["bulk_continuation"]
        assert set(first_scope["blockers"]) == {scope[0] for scope in scopes}
        assert not calls

    order = scopes[::-1] if overlap else scopes
    blocked = mod._rereview_change(args)
    assert "blocking finding" in blocked.content[0].text and calls == [order[0]]
    assert f"fixture-{order[1][0]}" in blocked.content[0].text
    if retry == "concurrent blocker":
        assert "bulk_continuation" not in lock["close_refused"]
        assert "note is unchanged" in mod._rereview_change(args).content[0].text
        assert calls == [order[0]]
        return

    continuation = lock["close_refused"]["bulk_continuation"]
    assert list(continuation["blockers"]) == [order[1][0]]
    with monkeypatch.context() as moved:
        moved.setattr(mod, "_focused_review_gate",
                      lambda _, cycle: cycle.update(_focused_review_range=("test-base", "other-head")))
        assert "the tested range changed" in mod._rereview_change(args).content[0].text
        assert calls == [order[0]]
    if retry == "blocked timeout":
        with monkeypatch.context() as transport:
            transport.setattr(mod, "_call_reviewer", timeout)
            timed_out = mod._rereview_change(args)
        assert "blocking finding" in timed_out.content[0].text
        assert lock["close_refused"]["bulk_continuation"] == continuation
        assert calls == [order[0]]
    completed = mod._rereview_change(args)
    if uncovered:
        assert "Cannot close yet" in completed.content[0].text
        remaining = lock["close_refused"]["bulk_continuation"]
        assert remaining["remaining"] == ["z-uncovered.py"]
        if retry == "pending timeout":
            with monkeypatch.context() as transport:
                transport.setattr(mod, "_call_reviewer", timeout)
                timed_out = mod._rereview_change(args)
            assert "Cannot close yet" in timed_out.content[0].text
            assert lock["close_refused"]["bulk_continuation"] == remaining
            assert calls == order
        if retry == "scan limited":
            def blocking_uncovered(prompt, timeout):
                files = _response(mod, prompt)
                files[0].update(verdict="FINDINGS", findings=[_finding("high", target="z-uncovered.py")])
                return json.dumps({"files": files})

            committed = mod._complete_blob_reviews(
                repo, template, {"head_sha": "test-head", "force_review": {"z-uncovered.py"}},
                blocking_uncovered, cap=1, reviewer_label="fixture", bulk=True)
            assert committed["verdicts"]["z-uncovered.py"] == "FINDINGS"
            prepared = mod._bulk_file

            def interrupted(repo, base, head, path, sha, deadline):
                if path == "z-uncovered.py":
                    raise TimeoutError("fixture stops before scanning the last pending blocker")
                return prepared(repo, base, head, path, sha, deadline)

            with monkeypatch.context() as stopped:
                stopped.setattr(mod, "_bulk_file", interrupted)
                refused = mod._rereview_change(args)
            assert "scan did not cover every path" in refused.content[0].text
            assert calls == order
            return

        if retry == "coverage moved":
            with mod._db() as conn:
                conn.execute("DELETE FROM bulk_path_reviews WHERE path='f00.py'")
            refused = mod._rereview_change(args)
            assert "outstanding exact review paths changed" in refused.content[0].text
            assert calls == order
            return
        completed = mod._rereview_change(args)
        order = [*order, ["z-uncovered.py"]]
    assert "passed bulk re-review" in completed.content[0].text
    assert calls == order and "close_refused" not in lock


@pytest.mark.parametrize(("path_write_fails", "prior_aggregate"), [(True, True), (False, True), (False, False)])
def test_public_rereview_recovers_blocker_with_stale_or_missing_aggregate(batch, monkeypatch, path_write_fails,
                                                                       prior_aggregate):
    mod, template, _, _ = batch
    repo = Path("/tmp")
    lock = {"task_id": "recovery"}
    monkeypatch.setattr(mod, "_verify_lock_for_task", lambda *_: (lock, None))
    monkeypatch.setattr(mod, "_read_lock", lambda _: lock)
    monkeypatch.setattr(mod, "_session_repo_path", lambda _: repo)
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=("test-base", "test-head")))
    monkeypatch.setattr(mod, "_write_lock", lambda *_: None)
    monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_focused_review_range", lambda *a: None)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_complexity", lambda *_: {"paths": ["app.py"], "files": 1, "lines": 5})
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda *_: "fixture")
    with mod._db() as writer:
        writer.execute(
            "INSERT INTO loop_cycles (id, task_id, cycle_num, completeness, quality, progress, composite, "
            "decision, outcome_note) VALUES (1, 'recovery', 1, 0, 0, 0, 0, 'LOOP', 'old evidence')"
        )
    if prior_aggregate:
        mod._record_review(1, "range-fixture", "fixture", "CLEAN", "[]", "old clean verdict")
    connect = sqlite3.connect
    clean_aggregate = mod._stored_review(1)

    def fail_batch_writer(database, *args, **kwargs):
        if kwargs.get("timeout", 0) > 0:
            raise sqlite3.OperationalError("fixture cannot write path verdicts")
        return connect(database, *args, **kwargs)

    def fail_aggregate(*args, **kwargs):
        raise sqlite3.OperationalError("fixture cannot write aggregate verdict")

    with monkeypatch.context() as unavailable:
        def finding(prompt, **kwargs):
            replies = _response(mod, prompt)
            replies[0].update(verdict="FINDINGS", findings=[_finding("high")])
            if path_write_fails:
                unavailable.setattr(mod.sqlite3, "connect", fail_batch_writer)
            return json.dumps({"files": replies})

        unavailable.setattr(mod, "_call_reviewer", finding)
        unavailable.setattr(mod, "_record_review", fail_aggregate)
        unavailable.setattr(mod, "_stored_review", lambda _: clean_aggregate)
        with pytest.raises(sqlite3.OperationalError, match="cannot write aggregate"):
            mod._complete_push_range_blobs(lock, {"id": 1}, require_full=True, budget_s=200)
    if path_write_fails:
        assert lock["close_refused"]["unrecorded_blobs"]
    else:
        assert lock["close_refused"]["verdict"] == "FINDINGS"
        lock.pop("close_refused")  # Recover from the durable path rows alone.
        with sqlite3.connect(mod.LOOP_DB) as db:
            assert db.execute(
                "SELECT verdict FROM bulk_path_reviews WHERE path='f00.py'").fetchone()[0] == "FINDINGS"
    if prior_aggregate:
        assert mod._stored_review(1)["verdict"] == "CLEAN"
    else:
        assert mod._stored_review(1) is None
    calls = []

    def repaired(prompt, **kwargs):
        calls.append(prompt)
        return json.dumps({"files": _response(mod, prompt)})

    monkeypatch.setattr(mod, "_call_reviewer", repaired)
    result = mod._rereview_change({"task_id": "recovery", "note": "New evidence for the unwritten blocker."})
    assert "passed bulk re-review" in result.content[0].text
    assert len(calls) == 1 and "close_refused" not in lock


def test_resolving_a_durable_dependency_does_not_cover_the_unwritten_group(batch):
    mod, template, blobs, _ = batch
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    repo = Path("/tmp")
    durable, unwritten = {"f00.py", "f01.py"}, {"f01.py", "f02.py"}

    def block_second(prompt, timeout):
        files = _response(mod, prompt)
        files[1].update(verdict="FINDINGS", findings=[_finding("high")])
        return json.dumps({"files": files})

    mod._complete_blob_reviews(repo, template, {"head_sha": "test-head", "force_review": durable},
                               block_second, cap=2, bulk=True)
    reviewed = []

    def clean_dependency(prompt, timeout):
        files = _response(mod, prompt)
        reviewed.append({file["path"] for file in files})
        return json.dumps({"files": files})

    result = mod._complete_blob_reviews(repo, template, {"head_sha": "test-head", "force_review": unwritten},
                                       clean_dependency, cap=2, bulk=True)
    assert reviewed == [durable]
    assert unwritten <= set(result["remaining_paths"])
    assert not result["recorded_forced_context"]


def test_public_rereview_rejects_changes_only_in_the_truncated_suffix(batch, monkeypatch):
    mod = batch[0]
    prefix = "한" * (mod.BULK_REVIEW_EVIDENCE_BYTES // 3)

    def invalid_dispatch(*args):
        pytest.fail("oversized evidence reached review admission")

    monkeypatch.setattr(mod, "_verify_lock_for_task", invalid_dispatch)
    for suffix in ("old evidence", "updated evidence"):
        result = mod._rereview_change({"task_id": "recovery", "note": f"{prefix}\n{suffix}"})
        assert result.is_error and "UTF-8 bytes" in result.content[0].text


@pytest.mark.parametrize("deadline_elapsed", [False, True])
def test_cached_rereview_does_not_spend_evidence_or_finalize_after_the_deadline(batch, monkeypatch,
                                                                            deadline_elapsed):
    mod, template, blobs, _ = batch
    assert not _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "fixture")
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_a, **_k: pytest.fail("cache hit called reviewer"))
    now = [mod.time.monotonic()]
    budget = mod.BLOB_REVIEW_MIN_CALL_S + 60
    deadline = now[0] + budget
    monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
    stored_review = mod._stored_review

    def read_review(cycle_id):
        if deadline_elapsed:
            now[0] = deadline + 1
        return stored_review(cycle_id)

    monkeypatch.setattr(mod, "_stored_review", read_review)
    persisted = []

    def delayed_note_write(**_kwargs):
        persisted.append(True)
        now[0] = deadline + 1

    cycle = {"id": 1, "outcome_note": "Evidence reserved for a real review", "_review_deadline": deadline,
             "_review_complexity": {"files": 1, "lines": 1}, "_persist_review_note": delayed_note_write}
    result = mod._review_bulk_gate({}, cycle, require_full=True, budget_s=budget, rereview=True)
    assert not persisted and mod._bulk_covered_paths(cycle["_bulk_rows"]) == set(blobs)
    if deadline_elapsed:
        assert result.is_error and "shared review window was spent" in result.content[0].text
        assert stored_review(1) is None
    else:
        assert result is None and stored_review(1)["verdict"] == "CLEAN"

        with mod._db() as writer:
            writer.execute(
                "INSERT INTO loop_cycles (id, task_id, cycle_num, completeness, quality, progress, composite, "
                "decision, outcome_note) VALUES (1, 'cached', 1, 0, 0, 0, 0, 'LOOP', 'prior evidence')"
            )
        lock = {"task_id": "cached"}
        monkeypatch.setattr(mod, "_verify_lock_for_task", lambda *_: (lock, None))
        monkeypatch.setattr(mod, "_read_lock", lambda *_: lock)
        monkeypatch.setattr(mod, "_focused_review_gate",
                            lambda _, cycle: cycle.update(_focused_review_range=("test-base", "test-head")))
        monkeypatch.setattr(mod, "_bulk_review_checkout_gate", lambda *_, **__: None)
        monkeypatch.setattr(mod, "_check_focused_review_range", lambda *_: None)
        monkeypatch.setattr(mod, "_complexity", lambda *_: {"files": 1, "lines": 1})
        response = mod._rereview_change({"task_id": "cached", "note": "new unreviewed evidence"})
        assert "already CLEAN. No new review was sent" in response.content[0].text
        with mod._db() as reader:
            assert reader.execute("SELECT outcome_note FROM loop_cycles WHERE id=1").fetchone()[0] == "prior evidence"


def test_checkout_validation_cannot_extend_the_shared_bulk_review_window(batch, monkeypatch):
    mod = batch[0]
    now = 100.0

    def validate(*args, **kwargs):
        nonlocal now
        now = 106.0

    _set_review_clock(mod, monkeypatch, lambda: now)
    monkeypatch.setattr(mod, "_bulk_review_checkout_gate", validate)
    monkeypatch.setattr(mod, "_complete_push_range_blobs",
                        lambda *a, **k: pytest.fail("checkout consumed the remaining review window"))
    block = mod._review_bulk_gate({}, {"_review_deadline": 105.0}, require_full=True, budget_s=5)
    assert block.is_error and "shared review window" in block.content[0].text


def test_replacement_scope_dispatch_error_is_actionable(batch, monkeypatch):
    mod, template, blobs, _ = batch
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "fixture")
    message = "The original blocking review context could not fit in one exact batch."

    def refused(*args, **kwargs):
        raise ValueError(message)

    monkeypatch.setattr(mod, "_bulk_blob_reviews", refused)
    block = mod._complete_push_range_blobs({}, {"id": 1}, require_full=True, cx={"lines": 1})
    assert message in block.content[0].text


def test_complete_cached_coverage_cannot_hide_preparation_refusal(batch, monkeypatch):
    mod, template, blobs, _ = batch
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test:reviewer")
    monkeypatch.setattr(mod, "_complete_blob_reviews", lambda *_, **__: {
        "remaining": [], "oversized": "the original sibling is owned by an active peer",
        "bulk_rows": {}, "bulk_coverage": ("test-base", "test-head", "rules", blobs, {}, {}),
    })
    result = mod._complete_push_range_blobs({}, {"id": 1}, cx={"lines": 1}, require_full=True)
    assert "preparation failed" in result.content[0].text and "active peer" in result.content[0].text


@pytest.mark.parametrize("case", ["finish", "timeout", "changed", "model", "replay", "block", "race", "repair",
                                  "resolved_model", "switched_model"])
def test_large_patch_close_resumes_only_exact_sections(batch, monkeypatch, case):
    mod, template, blobs, diffs = batch
    path = "f00.py"
    blobs.clear()
    blobs[path] = "a" * 40
    diffs[path] = "+\"안녕\"\n" * 80000
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    model = "test:reviewer"
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: model)
    monkeypatch.setattr(mod, "_mark_close_refused", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_record_review", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_stored_review", lambda _: None)
    requests = []

    def reviewer(prompt, **kwargs):
        material = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])
        entry, = material["files"]
        assert len(json.dumps(entry, ensure_ascii=False).encode()) <= mod.BULK_REVIEW_FILE_BYTES
        requests.append(entry)
        reply, = _response(mod, prompt)
        reply["part_id"] = entry["part_id"]
        if case == "timeout" and entry["part"] == 2 and len(requests) <= 4:
            raise TimeoutError()
        if len(requests) == 2:
            if case == "replay":
                reply["part_id"] = requests[0]["part_id"]
            if case in ("block", "repair"):
                reply.update(verdict="FINDINGS", findings=[_finding("high")])
            if case == "race":
                with mod._db() as conn:
                    conn.execute("UPDATE bulk_path_reviews SET write_id='other', verdict='FINDINGS', findings_json=?",
                                 (json.dumps([_finding("high")]),))
        text = json.dumps({"files": [reply]})
        if case == "resolved_model":
            return mod.CodexReviewText(text, "test:resolved")
        if case == "switched_model" and len(requests) > 1:
            return mod.CodexReviewText(text, "test:new")
        return text

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    cycle = {"id": 1}

    def close():
        return mod._complete_push_range_blobs(lock, cycle, cx={"lines": 1}, require_full=True,
                                              cap=mod.CLOSE_BLOBS_PER_WINDOW)

    assert close() is not None
    assert len(requests) == 1 and requests[0]["part"] == 1
    assert "uncovered exact path verdicts" in mod._write_review_receipt(
        state=lock, bulk_coverage=cycle["_bulk_coverage"])
    if case == "changed":
        diffs[path] += "+changed\n"
    if case == "model":
        model = "test:other"
    assert close() is not None
    if case == "switched_model":
        assert close() is not None
        assert [entry["part"] for entry in requests] == [1, 2, 1]
        del requests[:2]
    if case in ("model", "changed"):
        assert requests[-1]["part"] == 1
        return
    if case == "repair":
        diffs[path] += "+corrected\n"
        blobs[path] = "b" * 40
        requests.clear()
        cycle["_recheck_bulk_blockers"] = True
        assert close() is not None and requests[0]["part"] == 1
        return
    if case in ("block", "race"):
        assert close() is not None and len(requests) == 2
        assert not cycle["_bulk_coverage"][3]
        return
    if case in ("timeout", "replay"):
        assert close() is not None
        if case == "timeout":
            assert requests[1:4] == [requests[1]] * 3
            del requests[2:4]
        assert requests.pop() == requests[-1]
    for _ in range(requests[0]["parts"]):
        if close() is None:
            break
    assert [entry["part"] for entry in requests] == list(range(1, requests[0]["parts"] + 1))
    assert "".join(entry["diff"] for entry in requests) == diffs[path]
    assert mod._write_review_receipt(state=lock, bulk_coverage=cycle["_bulk_coverage"]) is None


def test_close_reviews_only_new_deployment_paths_and_publishes_both_ranges(batch, monkeypatch, tmp_path):
    mod, template, blobs, diffs = batch
    repo = Path("/tmp")
    lock = {"repo_path": str(repo), "repo_slug": "tmp"}
    push, wider = ("test-base", "test-head"), ("deployed", "test-head")
    upstream = "upstream.txt"
    blobs[upstream] = "a" * 40
    diffs[upstream] = "+upstream change\n"
    monkeypatch.setattr(mod, "_lock_repo", lambda _: repo)
    monkeypatch.setattr(mod, "_session_repo_path", lambda _: repo)
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test:reviewer")
    monkeypatch.setattr(mod, "_deployment_review_range", lambda *_: wider)
    original = mod._range_objects

    def objects(repo, base, head, **kwargs):
        values = original(repo, base, head, **kwargs)
        if base == push[0]:
            values.pop(upstream)
        return values

    monkeypatch.setattr(mod, "_range_objects", objects)
    monkeypatch.setattr(mod, "_session_push_blobs", lambda *a, **kw: (
        kw.get("review_base") or push[0],
        {p: blobs[p] for p in objects(repo, kw.get("review_base") or push[0], push[1])}, [], set(), []))
    monkeypatch.setattr(mod, "_bulk_patch", lambda _repo, path, args, deadline: diffs[path])
    requests = []

    def reviewer(prompt, **kwargs):
        files = _response(mod, prompt)
        requests.append({file["path"] for file in files})
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    cycle = {"id": 1, "_focused_review_range": push, "_review_caller_repo": repo,
             "_review_complexity": {"lines": 1}, "_review_deadline": time.monotonic() + 600}
    cycle["_deployment_range"] = wider
    assert mod._review_bulk_gate(lock, cycle, require_full=True, budget_s=600) is None
    assert requests == [set(blobs) - {upstream}, {upstream}]
    options = dict(state=lock, focused_range=push, bulk_coverage=cycle["_bulk_coverage"],
                   deployment_coverage=cycle["_deployment_coverage"])
    assert mod._write_review_receipt(**options) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    record = json.loads(receipt.read_text())
    assert set(record["reviewed_blobs"]) == set(blobs) - {upstream}
    assert record["deployment_review"]["reviewed_blobs"] == blobs
    checker_path = SERVER.parents[1] / "ops/scripts/lib/review-receipt-check.py"
    spec = importlib.util.spec_from_file_location("review_receipt", checker_path)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    assert checker.authorises(record, push[1], push[0], record["reviewed_blobs"])
    assert checker.authorises(record, wider[1], wider[0], blobs)
    assert not checker.authorises(record, push[1], push[0], blobs)
    assert not checker.authorises(record, wider[1], wider[0], record["reviewed_blobs"])
    assert not checker.authorises(dict(record, deployment_review={}), push[1], push[0], record["reviewed_blobs"])
    previous = receipt.read_bytes()
    # The deployment base changed between close planning and publication.
    assert "deployment review range changed" in mod._write_review_receipt(
        state=lock, focused_range=push, bulk_coverage=cycle["_bulk_coverage"], for_landing=True)
    assert receipt.read_bytes() == previous
    diffs[upstream] += "+unreviewed\n"
    assert "Git diff inputs changed" in mod._write_review_receipt(**options)
    assert receipt.read_bytes() == previous
    with sqlite3.connect(mod.LOOP_DB) as conn:
        conn.execute("UPDATE bulk_path_reviews SET verdict='FINDINGS' WHERE path=?", (upstream,))
    assert not checker.authorises(record, push[1], push[0], record["reviewed_blobs"])
    assert not checker.authorises(record, wider[1], wider[0], blobs)


def test_close_reviews_fourteen_files_in_one_request_and_keeps_receipt_coverage(batch, monkeypatch):
    mod, template, blobs, _ = batch
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test:reviewer")
    requests = []

    def reviewer(prompt, **kwargs):
        assert 0 < kwargs["timeout"] <= mod.CLOSE_TOTAL_BUDGET_S
        material = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])
        assert material["close_evidence"] == "Receipt covers the pinned tip.\nFocused tests passed."
        files = _response(mod, prompt)
        requests.append(files)
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    for _ in range(2):  # an identical retry uses the stored verdicts
        cycle = {"id": 1, "outcome_note": "Focused tests passed.", "close_note": "Receipt covers the pinned tip."}
        assert mod._complete_push_range_blobs({}, cycle, cx={"lines": 1}, require_full=True,
                                              cap=mod.CLOSE_BLOBS_PER_WINDOW) is None
    assert len(requests) == 1
    assert {file["path"]: file["blob_sha"] for file in requests[0]} == blobs
    result = _judge(batch, lambda _: pytest.fail("accepted verdicts are reusable"))
    assert mod._bulk_covered_paths(result["bulk_rows"]) == set(blobs)


@pytest.mark.parametrize(("case", "models"), [
    ("escalate", ["gpt-6.2-sol", "gpt-6.3-astra"]),
    ("block", ["gpt-6.2-sol"]),
    ("escalate-block", ["gpt-6.2-sol", "gpt-6.3-astra"]),
    ("deep", ["gpt-6.3-astra"]),
])
def test_codex_batch_routes_exact_blobs_and_reuses_verdicts(batch, monkeypatch, case, models):
    from fleet_lib import codex_reviewer

    mod, template, blobs, diffs = batch
    cx = {"paths": ["src/simple.py", "tests/test_simple.py"], "files": 2, "lines": 25}
    if case != "deep":
        blobs["tests/test_simple.py"] = blobs.pop("f00.py")
        diffs["tests/test_simple.py"] = diffs.pop("f00.py")
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "codex")
    monkeypatch.setattr(mod, "_mark_close_refused", lambda *_, **__: None)
    monkeypatch.setattr(mod, "_push_range_blobs", lambda *_: blobs)
    monkeypatch.setattr(mod, "_blob_paths_for",
                        lambda _, shas: [path for path, sha in blobs.items() if sha in shas])
    settings = {}
    monkeypatch.setattr(codex_reviewer, "_setting", lambda name, _env, default="": settings.get(name, default))
    blocking = case in ("block", "escalate-block")
    requests = []
    timeouts = []

    def transport(_cmd, prompt, *, model, timeout, env):
        assert 0 < timeout <= 200
        files = _response(mod, prompt)
        requests.append((model, files))
        timeouts.append(timeout)
        usage = {"prompt_tokens": 100, "completion_tokens": 28}
        if case.startswith("escalate") and len(requests) == 1:
            return '{"verdict":"ABSTAIN","findings":[]}', usage
        if blocking:
            files[0].update(verdict="FINDINGS", findings=[_finding("high", "block")])
        return json.dumps({"files": files}), usage

    monkeypatch.setattr(codex_reviewer, "run_isolated_review", transport)
    for _ in range(2):
        refusal = mod._complete_push_range_blobs(
            {}, {"id": 1}, cx=cx, require_full=True, budget_s=200, cap=mod.CLOSE_BLOBS_PER_WINDOW)
        assert (refusal is not None) == blocking
        settings["CODEX_REVIEWER_MODEL"] = "gpt-6.1-sol"
    assert [model for model, _ in requests] == models
    if len(timeouts) == 2:
        assert timeouts[1] <= timeouts[0]
    for _, files in requests:
        assert {row["path"]: row["blob_sha"] for row in files} == blobs
    with mod._db() as conn:
        rows = conn.execute(
            "SELECT path, blob_sha, verdict, reviewer_model FROM bulk_path_reviews").fetchall()
        assert {row[0]: row[1] for row in rows} == blobs
        assert {row[3] for row in rows} == {f"codex:requested:{models[-1]}"}
        assert sum(row[2] == "FINDINGS" for row in rows) == int(blocking)
        if blocking:
            assert conn.execute("SELECT reviewer_model FROM adversarial_reviews WHERE cycle_id=1"
                                ).fetchone()[0] == f"codex:requested:{models[-1]}"
        assert conn.execute("SELECT count(*) FROM review_calls").fetchone()[0] == len(models)


def test_a_routine_cached_batch_cannot_satisfy_a_later_deep_requirement(batch, monkeypatch):
    from fleet_lib import codex_reviewer

    mod, template, blobs, diffs = batch
    blobs["tests/test_simple.py"] = blobs.pop("f00.py")
    diffs["tests/test_simple.py"] = diffs.pop("f00.py")
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "codex")
    monkeypatch.setattr(codex_reviewer, "_setting", lambda name, env, default="": default)
    requests = []

    def transport(_cmd, prompt, *, model, **_kwargs):
        reply = _response(mod, prompt)
        requests.append((model, {row["path"]: row["blob_sha"] for row in reply}))
        return json.dumps({"files": reply}), {}

    monkeypatch.setattr(codex_reviewer, "run_isolated_review", transport)
    routine = {"paths": ["src/simple.py", "tests/test_simple.py"], "files": 2, "lines": 25}
    deep = {"paths": ["ops/scripts/pre-push-pull"], "files": 1, "lines": 25}
    for scope in (routine, deep, routine):
        assert mod._complete_push_range_blobs({}, {"id": 1}, cx=scope, require_full=True, budget_s=200) is None
    assert requests == [(codex_reviewer.SOL_MODEL, blobs), (codex_reviewer.ASTRA_MODEL, blobs)]


@pytest.mark.parametrize("invalid", [
    "missing", "mismatched", "wrong-path", "duplicate", "abstain", "duplicate-files", "duplicate-findings",
    "unsupported-label", "advisory-only-findings", "incomplete-finding", "duplicate-finding-id",
])
def test_an_incomplete_batch_credits_no_files(batch, invalid):
    mod, template, blobs, _ = batch
    attempts = []

    def responder(prompt):
        attempts.append(1)
        files = _response(mod, prompt)
        if invalid == "missing":
            files.pop()
        elif invalid == "mismatched":
            files[-1]["blob_sha"] = "f" * 40
        elif invalid == "wrong-path":
            files[-1]["path"] = "unsubmitted.py"
        elif invalid == "abstain":
            files[-1]["verdict"] = "ABSTAIN"
        elif invalid == "unsupported-label":
            files[-1]["verdict"] = "APPROVE"
        elif invalid == "advisory-only-findings":
            files[-1].update(verdict="FINDINGS", findings=[_finding("medium")])
        elif invalid == "incomplete-finding":
            files[-1].update(verdict="FINDINGS", findings=[{"severity": "high"}])
        elif invalid == "duplicate-finding-id":
            for file in files[:2]:
                file["findings"] = [_finding("low", target=file["path"])]
        elif invalid == "duplicate-files":
            return '{"files":[],"files":' + json.dumps(files) + '}'
        elif invalid == "duplicate-findings":
            payload = json.dumps({"files": files})
            return payload.replace('"findings": []', '"findings": [{"severity":"high"}], "findings": []', 1)
        else:
            files.append(files[-1])
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert attempts == [1]
    assert result["calls"] == 0
    assert set(result["remaining"]) == set(blobs.values())
    assert not result["bulk_rows"]


def test_findings_severity_controls_coverage_even_if_the_batch_mislabels_their_verdict(batch):
    mod, template, blobs, _ = batch

    def responder(prompt):
        files = _response(mod, prompt)
        for index, (file, severity) in enumerate(zip(files[:2], ("low", "high"), strict=True)):
            file["findings"] = [_finding(severity, f"ADV-fixture-{index}", file["path"])]
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert [finding["severity"] for finding in result["blocking"]] == ["high"]
    assert mod._bulk_covered_paths(result["bulk_rows"]) == set(blobs) - {"f01.py"}


def test_a_clean_alias_cannot_erase_a_cross_file_high_finding(batch):
    mod, template, blobs, diffs = batch
    blobs["f01.py"] = blobs["f00.py"]

    def responder(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[_finding("high", "ADV-0-1", "f01.py:1", "failure")])
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert [finding["finding_id"] for finding in result["blocking"]] == ["ADV-0-1"]
    assert "f00.py" not in mod._bulk_covered_paths(result["bulk_rows"])
    assert "f01.py" in mod._bulk_covered_paths(result["bulk_rows"])
    retry = _judge(batch, lambda _: pytest.fail("a recorded blocking verdict cannot be re-rolled"))
    assert retry["remaining_paths"] == ["f00.py"]
    assert [f["finding_id"] for f in retry["blocking"]] == ["ADV-0-1"]
    blobs["f01.py"] = "a" * 40
    diffs["f01.py"] += "+fix the cross-file issue\n"

    def fixed(prompt):
        files = _response(mod, prompt)
        assert [f["path"] for f in files][:2] == ["f00.py", "f01.py"]
        return json.dumps({"files": files})

    assert not _judge(batch, fixed, recheck_blockers=True)["remaining"]

def test_byte_limit_defers_an_alias_without_crediting_it(batch, monkeypatch):
    mod, template, blobs, diffs = batch
    blobs["f01.py"] = blobs["f00.py"]
    monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", 900)
    for path in diffs:
        diffs[path] += "x" * 425

    def responder(prompt):
        files = _response(mod, prompt)
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert result["calls"] == 1
    assert mod._bulk_covered_paths(result["bulk_rows"]) == {"f00.py"}
    assert "f01.py" in result["remaining_paths"]


def test_a_full_batch_defers_intact_files_and_single_oversize_item_is_refused(batch, monkeypatch):
    mod, _, blobs, diffs = batch
    monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", 900)
    diffs.update({path: diff + "x" * 425 for path, diff in diffs.items()})
    requests = []

    def responder(prompt):
        requests.append(prompt)
        return json.dumps({"files": _response(mod, prompt)})

    result = _judge(batch, responder)
    assert len(requests) == result["calls"] == 1
    assert diffs["f00.py"] == json.loads(requests[0].rpartition(mod.REVIEW_MARKER)[2])["files"][0]["diff"]
    assert set(result["remaining"]) == set(blobs.values()) - {blobs["f00.py"]}
    diffs["f01.py"] += "x" * 900
    result = _judge(batch, responder)
    assert len(requests) == 2
    paths = [file["path"] for file in json.loads(requests[1].rpartition(mod.REVIEW_MARKER)[2])["files"]]
    assert paths == ["f02.py"]
    assert blobs["f02.py"] not in result["remaining"]
    assert "f01.py" in result["oversized"]
    assert blobs["f01.py"] in result["remaining"]


@pytest.mark.parametrize("duplicates", [0, 2])
def test_requires_one_standalone_template_marker(batch, duplicates):
    mod, _, blobs, _ = batch
    template = f"Inline mention `{mod.REVIEW_MARKER}`\n" + (f"{mod.REVIEW_MARKER}\n" * duplicates)
    with pytest.raises(ValueError, match="one standalone material marker"):
        mod._bulk_blob_reviews(template, {}, [], lambda _: pytest.fail("fail before calling the reviewer"), 16)


def test_default_batch_can_exceed_the_individual_file_limit(batch):
    mod, _, blobs, diffs = batch
    diffs["f00.py"] += "x" * (100 * 1024)
    diffs["f01.py"] += "x" * (100 * 1024)
    diffs["f02.py"] += "x" * (160 * 1024)
    diffs["f03.py"] += "x" * (70 * 1024)
    batches = []

    def responder(prompt):
        files = _response(mod, prompt)
        material = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])
        assert all(file["diff"] == diffs[file["path"]] for file in material["files"])
        batches.append([file["path"] for file in files])
        return json.dumps({"files": files})

    _judge(batch, responder)
    result = _judge(batch, responder)
    assert batches == [["f00.py", "f01.py"], list(blobs)[3:]]
    assert result["remaining"] == [blobs["f02.py"]]
    assert "f02.py" in result["oversized"]


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_unchanged_sibling_disposition_uses_exact_git_objects(batch, tmp_path):
    mod = batch[0]
    repo = tmp_path / "real-sibling"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", *args],
            text=True).strip()

    git("init", "-q")
    sibling = repo / "sibling.py"
    sibling.write_text("value = 1\n")
    git("add", "sibling.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    sibling.write_text("value = 2\n")
    git("commit", "-qam", "change")
    changed = git("rev-parse", "HEAD")
    sibling.write_text("value = 1\n")
    git("commit", "-qam", "restore")
    head = git("rev-parse", "HEAD")
    deadline = time.monotonic() + 10
    assert mod._bulk_reverted_siblings(repo, base, head, {"sibling.py", "absent.py"}, deadline) == {
        "sibling.py": f"100644 blob {git('rev-parse', 'HEAD:sibling.py')}",
        "absent.py": "absent at both revisions",
    }
    with pytest.raises(ValueError, match="change outside the prepared range"):
        mod._bulk_reverted_siblings(repo, base, changed, {"sibling.py"}, deadline)


def test_real_git_binary_diff_cannot_earn_a_text_receipt(batch, tmp_path):
    mod, template, blobs, diffs = batch
    before, after = tmp_path / "before", tmp_path / "after"
    before.write_bytes(b"\x00before")
    after.write_bytes(b"\x00after")
    diff = subprocess.run(["git", "diff", "--no-index", "--patch", "--numstat", str(before), str(after)],
                          capture_output=True, text=True)
    assert diff.returncode == 1 and diff.stdout.startswith("-\t-\t")
    diffs["f00.py"] = diff.stdout

    def responder(prompt):
        files = _response(mod, prompt)
        assert len(files) == 13 and all(file["path"] != "f00.py" for file in files)
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert blobs["f00.py"] in result["remaining"] and result["calls"] == 13
    assert "cannot be reviewed as text" in result["oversized"]


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_real_rename_requires_both_paths_at_close_and_push(batch, tmp_path, monkeypatch):
    mod, template, _, _ = batch
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    git("init", "-q")
    git("config", "diff.renames", "true")
    git("commit", "--allow-empty", "-qm", "root")
    (repo / "before.py").write_text("value = 1\n")
    git("add", "before.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    git("mv", "before.py", "after.py")
    git("commit", "-qm", "rename")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/default", head)
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/default")
    assert git("merge-base", "origin/HEAD", head) == head
    assert git("merge-base", "origin/main", head) == base
    assert git("diff", "--name-only", base, head) == "after.py"

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        assert [f["path"] for f in files] == ["after.py", "before.py"]
        assert files[1]["blob_sha"] == mod.BLOB_DELETED
        return json.dumps({"files": files})

    result = mod._complete_blob_reviews(repo, template, {"head_sha": head}, reviewer, bulk=True)
    assert not result["remaining"]
    assert result["bulk_coverage"][:2] == (base, head)
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    lock = {"repo_path": str(repo), "repo_slug": repo.name}
    assert mod._write_review_receipt(state=lock, bulk_coverage=result["bulk_coverage"]) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    checker = SERVER.parent.parent / mod._REVIEW_RECEIPT_CHECK_REL

    def check():
        return subprocess.check_output(
            [sys.executable, str(checker), str(receipt), head, base, "--repo", str(repo)],
            text=True).strip()

    assert check() == "1"
    data = json.loads(receipt.read_text())
    del data["reviewed_blobs"]["before.py"]
    receipt.write_text(json.dumps(data))
    assert check() == "0"

    # The exact path and Git objects stay fixed while Git's effective diff policy changes.
    (repo / ".git" / "info" / "attributes").write_text("after.py -diff\n")
    assert "binary diff" in mod._write_review_receipt(
        state=lock, bulk_coverage=result["bulk_coverage"])

    after_attributes_change = mod._complete_blob_reviews(
        repo, template, {"head_sha": head},
        lambda *_a, **_kw: pytest.fail("binary sibling cannot justify buying a new deletion verdict"), bulk=True)
    assert after_attributes_change["remaining_paths"] == ["after.py", "before.py"]
    assert "binary diff" in after_attributes_change["oversized"]


def test_bulk_receipt_incorporates_peer_verdicts_without_requesting_peer_files(batch, monkeypatch,
                                                                           tmp_path):
    mod, template, blobs, _ = batch
    paths = list(blobs)
    calls = []

    def scope(_repo, sid, *, active_peers_only, **_):
        assert active_peers_only
        owned = set(paths[:7] if sid == "first" else paths[7:])
        peers = set(blobs) - owned
        return "test-base", dict(blobs), [], peers, sorted(peers)

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        calls.append([file["path"] for file in files])
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_session_push_blobs", scope)
    first, second = (mod._complete_blob_reviews(
        Path("/tmp"), template, {"head_sha": "test-head", "sid": sid}, reviewer, bulk=True)
        for sid in ("first", "second"))
    assert first["remaining_paths"] == paths[7:]
    assert not second["remaining_paths"]
    first_retry = mod._complete_blob_reviews(
        Path("/tmp"), template, {"head_sha": "test-head", "sid": "first"}, reviewer, bulk=True)
    assert not first_retry["remaining_paths"]
    assert calls == [paths[:7], paths[7:]]
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    for outcome in (second, first_retry):
        assert mod._write_review_receipt(state={"repo_path": "/tmp", "repo_slug": "tmp"},
                                         bulk_coverage=outcome["bulk_coverage"]) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    assert json.loads(receipt.read_text())["reviewed_blobs"] == blobs


def test_contention_opening_the_review_database_leaves_paths_uncovered(batch, monkeypatch, tmp_path):
    mod, template, blobs, _ = batch
    locked_db = tmp_path / "locked.db"
    monkeypatch.setattr(mod, "LOOP_DB", locked_db)
    peer = sqlite3.connect(locked_db)
    try:
        peer.execute("BEGIN EXCLUSIVE")
        started = mod.time.monotonic()
        result = mod._complete_blob_reviews(
            Path("/tmp"), template, {"head_sha": "test-head"},
            lambda _, **kwargs: pytest.fail("database contention must stop the review"),
            budget_s=0.02, bulk=True)
        assert mod.time.monotonic() - started < 1
        assert result["remaining_paths"] == list(blobs)
        assert "locked" in result["oversized"] or "exhausted" in result["oversized"]
    finally:
        peer.close()

    # The ordinary governance entry point can still initialize the database.
    mod._db().close()
    assert not _judge(batch, lambda prompt, **_: json.dumps({"files": _response(mod, prompt)}))["remaining"]


def test_range_resolution_consumes_the_same_deadline_as_transport(batch, monkeypatch):
    mod, template, blobs, _ = batch
    elapsed = 0.0

    def scope(*args, **kwargs):
        nonlocal elapsed
        assert kwargs["deadline"] == 25
        elapsed += 20
        return "test-base", blobs, [], set(), []

    def reviewer(prompt, *, timeout):
        assert timeout == 5
        return json.dumps({"files": _response(mod, prompt)})

    monkeypatch.setattr(mod, "_session_push_blobs", scope)
    _set_review_clock(mod, monkeypatch, lambda: elapsed)
    result = mod._complete_blob_reviews(
        Path("/tmp"), template, {"head_sha": "test-head"}, reviewer, budget_s=25, bulk=True)
    assert not result["remaining"]


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_repository_lookup_has_only_the_remaining_close_window(batch, monkeypatch):
    mod, _, _, _ = batch
    _set_review_clock(mod, monkeypatch, lambda: 20.0)

    def common_dir(repo, *, timeout):
        assert timeout == 0.25
        return repo / ".git"

    monkeypatch.setattr(mod, "_git_common_dir", common_dir)
    assert mod._bulk_repo_key(Path("/tmp"), 20.25) == "/tmp/.git"


def test_starved_close_does_not_start_head_lookup(batch, monkeypatch):
    mod, template, _, _ = batch
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_mark_close_refused", lambda *_: None)
    monkeypatch.setattr(mod, "_git_capture", lambda *a, **k: pytest.fail("no time remains for Git"))
    outcome = mod._complete_push_range_blobs({}, {"id": 1}, cx={"lines": 1},
                                             require_full=True, budget_s=0.25)
    assert "NO usable window" in outcome.content[0].text


def test_contention_after_reviewer_reply_cannot_outlive_the_close_window(batch):
    mod, template, blobs, _ = batch
    clock = mod.time.monotonic
    peer = sqlite3.connect(mod.LOOP_DB, check_same_thread=False)

    def reviewer(prompt, **_):
        peer.execute("BEGIN IMMEDIATE")
        return json.dumps({"files": _response(mod, prompt)})

    try:
        start = clock()
        result = mod._complete_blob_reviews(Path("/tmp"), template, {"head_sha": "test-head"},
                                            reviewer, budget_s=0.3, bulk=True)
        assert clock() - start < 2
    finally:
        peer.close()

    assert result["remaining_paths"] == list(blobs)
    assert not result["verdicts"]
    with sqlite3.connect(mod.LOOP_DB) as conn:
        assert conn.execute("SELECT count(*) FROM bulk_path_reviews").fetchone()[0] == 0


@pytest.mark.parametrize("after_pass", [False, True])
def test_a_replaced_cached_verdict_cannot_authorise_a_receipt(batch, monkeypatch, tmp_path, after_pass):
    mod, template, blobs, diffs = batch
    target = "f00.py"

    def replace_verdict():
        conn = mod._db()
        try:
            with conn:
                conn.execute("UPDATE bulk_path_reviews SET verdict='FINDINGS', findings_json=?, write_id=?"
                             " WHERE path=?", (json.dumps([{"severity": "high", "finding_id": "peer"}]),
                                                "peer-version", target))
        finally:
            conn.close()

    def reviewer(prompt, **_):
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == ["new.py"]
        if not after_pass:
            replace_verdict()
        return json.dumps({"files": files})

    assert not _judge(batch, lambda prompt, **_: json.dumps({"files": _response(mod, prompt)}))["remaining"]
    blobs["new.py"] = "a" * 40
    diffs["new.py"] = "diff for new.py\n+new material\n"
    outcome = _judge(batch, reviewer)
    if after_pass:
        assert not outcome["remaining"]
        replace_verdict()
    else:
        assert outcome["remaining_paths"] == [target]
        assert outcome["blocking"][0]["finding_id"] == "peer"
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    refusal = mod._write_review_receipt(state={"repo_path": "/tmp", "repo_slug": "tmp"},
                                        bulk_coverage=outcome["bulk_coverage"])
    assert "exact" in refusal
    assert not list(tmp_path.glob(".reviewed-*.json"))


def test_new_medium_finding_requires_rechecking_before_receipt(batch, monkeypatch, tmp_path):
    mod, template, _, _ = batch
    result = _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))
    assert not result["remaining"]
    with sqlite3.connect(mod.LOOP_DB) as conn:
        conn.execute("UPDATE bulk_path_reviews SET write_id=?, findings_json=? WHERE path=?",
                     ("later", json.dumps([{"severity": "medium", "finding_id": "peer-medium"}]), "f00.py"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    refusal = mod._write_review_receipt(state={"repo_path": "/tmp", "repo_slug": "tmp"},
                                        bulk_coverage=result["bulk_coverage"])
    assert "changed after the findings check" in refusal
    assert not list(tmp_path.glob(".reviewed-*.json"))


def test_explicit_bulk_blocker_cannot_be_downgraded_into_coverage(batch, monkeypatch, tmp_path):
    mod, template, _, _ = batch
    finding = _finding("high", "bulk-high", evidence="MATERIAL LIMIT")
    finding["recommendation"] = "Show the full material."
    assert mod._blocking_findings(json.dumps([finding]))[0] == []

    def reviewer(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[finding])
        return json.dumps({"files": files})

    result = _judge(batch, reviewer)
    assert result["remaining_paths"] == ["f00.py"]
    assert result["blocking"][0]["finding_id"] == "bulk-high"
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    refusal = mod._write_review_receipt(state={"repo_path": "/tmp", "repo_slug": "tmp"},
                                        bulk_coverage=result["bulk_coverage"])
    assert "uncovered exact path" in refusal
    assert not list(tmp_path.glob(".reviewed-*.json"))


@pytest.mark.parametrize("batch", [True], indirect=True)
@pytest.mark.parametrize("file_becomes_tree", [True, False])
def test_file_and_tree_replacements_receive_exact_verdicts(batch, monkeypatch, tmp_path, file_becomes_tree):
    mod, template, _, _ = batch
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    parent = repo / "entry"
    child = parent / "child.py"
    before, after = (parent, child) if file_becomes_tree else (child, parent)
    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "root")
    before.parent.mkdir(exist_ok=True)
    before.write_text("previous content\n")
    git("add", "--all")
    git("commit", "-qm", "base")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    before.unlink()
    if file_becomes_tree:
        parent.mkdir()
    else:
        parent.rmdir()
    after.write_text("replacement content\n")
    git("add", "--all")
    git("commit", "-qm", "replace")

    def reviewer(prompt, **_):
        payload = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])["files"]
        entries = {file["path"]: file for file in payload}
        assert set(entries) == {"entry", "entry/child.py"}
        removed = entries[before.relative_to(repo).as_posix()]
        added = entries[after.relative_to(repo).as_posix()]
        assert removed["blob_sha"] == mod.BLOB_DELETED
        assert "-previous content" in removed["diff"] and "+replacement content" not in removed["diff"]
        assert "+replacement content" in added["diff"] and "-previous content" not in added["diff"]
        return json.dumps({"files": _response(mod, prompt)})

    result = mod._complete_blob_reviews(
        repo, template, {"head_sha": git("rev-parse", "HEAD")}, reviewer, bulk=True)
    assert not result["remaining"]
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    assert mod._write_review_receipt(state={"repo_path": str(repo), "repo_slug": repo.name},
                                     bulk_coverage=result["bulk_coverage"]) is None


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_bulk_patch_preserves_carriage_returns_and_ignores_replacement_objects(batch, monkeypatch, tmp_path):
    mod, template, _, _ = batch
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("commit", "--allow-empty", "-qm", "root")
    path = repo / "text.txt"
    path.write_bytes(b"surrounding line\none\ntwo\n")
    git("add", "text.txt")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    path.write_bytes(b"surrounding line\none\r\ntwo\r\n")
    git("add", "text.txt")
    git("commit", "-qm", "change line endings")
    head = git("rev-parse", "HEAD")
    git("replace", head, base)
    assert git("diff", base, head) == ""

    def reviewer(prompt, **_):
        file, = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])["files"]
        assert "-one\n-two\n+one\r\n+two\r\n" in file["diff"]
        return json.dumps({"files": _response(mod, prompt)})

    result = mod._complete_blob_reviews(
        repo, template, {"head_sha": head}, reviewer, bulk=True)
    assert not result["remaining"]
    sha = git("--no-replace-objects", "rev-parse", f"{head}:text.txt")
    patch_before = mod._bulk_file(repo, base, head, "text.txt", sha, mod.time.monotonic() + 10)
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=0")
    ambient = git("--no-replace-objects", "diff", "-U3", base, head)
    assert "\n surrounding line\n" not in ambient
    assert "\n surrounding line\n" in patch_before[0]["diff"]
    assert mod._bulk_file(repo, base, head, "text.txt", sha, mod.time.monotonic() + 10) == patch_before
    assert not mod._complete_blob_reviews(
        repo, template, {"head_sha": head},
        lambda *a, **kw: pytest.fail("identical pinned rendering reuses the verdict"),
        bulk=True)["remaining"]
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    assert mod._write_review_receipt(state={"repo_path": str(repo), "repo_slug": repo.name},
                                     bulk_coverage=result["bulk_coverage"]) is None
    receipt, = tmp_path.glob(".reviewed-*.json")
    checker = SERVER.parent.parent / mod._REVIEW_RECEIPT_CHECK_REL
    assert subprocess.check_output(
        [sys.executable, str(checker), str(receipt), head, base, "--repo", str(repo)],
        text=True).strip() == "1"


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_a_transient_git_rendering_change_earns_coverage_only_for_the_bytes_sent(batch, monkeypatch, tmp_path):
    mod, template, _, _ = batch
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    git("init", "-q")
    git("config", "diff.noprefix", "false")
    git("commit", "--allow-empty", "-qm", "base")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    (repo / "one.txt").write_text("one\n")
    (repo / "two.txt").write_text("two\n")
    git("add", "--all")
    git("commit", "-qm", "two paths")
    head = git("rev-parse", "HEAD")
    capture = mod._bulk_patch

    def transient_config(*args):
        git("config", "diff.noprefix", "true")
        try:
            return capture(*args)
        finally:
            git("config", "diff.noprefix", "false")

    requests = []

    def reviewer(prompt, **_):
        files = json.loads(prompt.rpartition(mod.REVIEW_MARKER)[2])["files"]
        requests.append([file["diff"] for file in files])
        return json.dumps({"files": _response(mod, prompt)})

    args = (repo, template, {"head_sha": head}, reviewer)
    with monkeypatch.context() as patch:
        patch.setattr(mod, "_bulk_patch", transient_config)
        first = mod._complete_blob_reviews(*args, bulk=True)

    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    lock = {"repo_path": str(repo), "repo_slug": repo.name}
    assert "Git diff inputs changed" in mod._write_review_receipt(state=lock, bulk_coverage=first["bulk_coverage"])
    assert not mod._complete_blob_reviews(*args, bulk=True)["remaining"]
    assert len(requests) == 2 and all(len(wave) == 2 for wave in requests)
    assert "+++ one.txt" in requests[0][0] and "+++ b/one.txt" in requests[1][0]
    assert not mod._complete_blob_reviews(*args, bulk=True)["remaining"]
    assert len(requests) == 2


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_git_patch_capture_stops_at_the_file_limit_and_reaps_the_child(batch, monkeypatch, tmp_path):
    mod, _, _, _ = batch
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "large.txt").write_bytes(b"x" * (4 * 1024 * 1024) + b"\n")
    git("add", "large.txt")
    git("commit", "-qm", "large")
    head = git("rev-parse", "HEAD")
    sha = git("rev-parse", "HEAD:large.txt")
    popen, read = subprocess.Popen, os.read
    processes, lengths = [], []

    def track_process(*args, **kwargs):
        proc = popen(*args, **kwargs)
        processes.append(proc)
        return proc

    def track_read(fd, size):
        data = read(fd, size)
        lengths.append(len(data))
        return data

    monkeypatch.setattr(subprocess, "Popen", track_process)
    monkeypatch.setattr(os, "read", track_read)
    with pytest.raises(ValueError, match="individual file limit"):
        mod._bulk_file(repo, base, head, "large.txt", sha, mod.time.monotonic() + 5)
    assert sum(lengths) == mod.BULK_REVIEW_FILE_BYTES + 1
    proc, = processes
    assert proc.poll() is not None and proc.stdout.closed


@pytest.mark.parametrize("batch", [True], indirect=True)
def test_submodule_patch_and_verdict_are_independent_of_local_checkout(batch, tmp_path):
    mod, template, _, _ = batch
    repo, module = tmp_path / "repo", tmp_path / "module"
    repo.mkdir()
    module.mkdir()

    def git(cwd, *args):
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "user.name=Test", "-c",
             "user.email=test@example.com", *args], text=True).strip()

    git(module, "init", "-q")
    git(module, "commit", "--allow-empty", "-qm", "module base")
    old = git(module, "rev-parse", "HEAD")
    (module / "changed.txt").write_text("module content\n")
    git(module, "add", "changed.txt")
    git(module, "commit", "-qm", "module change")
    new = git(module, "rev-parse", "HEAD")

    git(repo, "init", "-q")
    git(repo, "config", "diff.submodule", "diff")
    git(repo, "commit", "--allow-empty", "-qm", "root")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{old},vendor")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "config", "remote.origin.url", ".")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "update-index", "--cacheinfo", f"160000,{new},vendor")
    git(repo, "commit", "-qm", "update submodule pointer")
    head = git(repo, "rev-parse", "HEAD")
    initial = mod._bulk_file(repo, base, head, "vendor", new, mod.time.monotonic() + 10)
    assert f"-Subproject commit {old}\n+Subproject commit {new}" in initial[0]["diff"]

    assert not mod._complete_blob_reviews(
        repo, template, {"head_sha": head},
        lambda prompt, **_: json.dumps({"files": _response(mod, prompt)}), bulk=True)["remaining"]
    git(repo, "clone", "-q", str(module), "vendor")
    assert mod._bulk_file(repo, base, head, "vendor", new, mod.time.monotonic() + 10) == initial
    assert not mod._complete_blob_reviews(
        repo, template, {"head_sha": head}, lambda _, **kwargs: pytest.fail("reuse the exact gitlink verdict"),
        bulk=True)["remaining"]
