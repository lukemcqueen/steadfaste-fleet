"""A production review batch credits only explicit verdicts for its exact blobs."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


SERVER = Path(os.environ.get("SERVER_UNDER_TEST") or
              Path(__file__).resolve().parents[1] / "mcp-servers" / "loop-gov-mcp.py")


@pytest.fixture
def batch(monkeypatch, tmp_path):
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
        if args[:1] == ("merge-base",):
            return "test-base"
        if args[:2] == ("diff", "--name-only"):
            return "\n".join(blobs)
        if args[:2] == ("rev-parse", "--verify"):
            head, _, path = args[-1].partition(":")
            assert head == "test-head"
            return "" if blobs[path] == mod.BLOB_DELETED else blobs[path]
        assert args[:2] == ("--literal-pathspecs", "diff"), args
        assert "test-base..test-head" in args
        return diffs[args[-1]]

    monkeypatch.setattr(mod, "_git_capture", git)
    monkeypatch.setattr(mod, "_bulk_repo_key", lambda repo: str(repo / ".git"))
    monkeypatch.setattr(mod, "_range_blobs", lambda *_: dict(blobs))
    monkeypatch.setattr(mod, "_session_push_blobs",
                        lambda *_: ("test-base", blobs, [], set(), []))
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


def _judge(batch, responder, repo=Path("/tmp")):
    mod, template, _, _ = batch
    return mod._complete_blob_reviews(repo, template, {"head_sha": "test-head"},
                                      responder, cap=mod.CLOSE_BLOBS_PER_WINDOW,
                                      reviewer_label="test:reviewer", bulk=True)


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
    monkeypatch.setattr(mod, "_session_push_blobs", lambda *_: ("test-base", {}, [path], set(), []))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    lock = {"repo_path": "/tmp", "repo_slug": "tmp"}
    assert "uncovered exact path verdicts" in mod._write_review_receipt(
        state=lock, bulk_coverage=("test-base", "test-head", mod._rules_rev(template), {}))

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
    _judge(batch, lambda prompt: json.dumps({"files": _response(mod, prompt)}))
    diffs["f01.py"] += "+different sibling context\n"

    def responder(prompt):
        files = _response(mod, prompt)
        context = json.dumps({f["path"]: (f["blob_sha"], mod._bulk_diff_hash({"diff": diffs[f["path"]]}))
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
    assert bool(result["blocking"]) is refresh_context
    conn = mod._db()
    try:
        assert conn.execute("SELECT verdict FROM bulk_path_reviews WHERE path=?", (target,)).fetchone()[0] == "FINDINGS"
    finally:
        conn.close()


def test_the_deadline_bounds_the_snapshot_of_a_range_larger_than_one_batch(batch, monkeypatch):
    mod, template, blobs, _ = batch
    elapsed = 0
    visited = []
    read_file = mod._bulk_file

    def slow_file(repo, base, head, path, sha, deadline):
        nonlocal elapsed
        result = read_file(repo, base, head, path, sha, deadline)
        visited.append(path)
        elapsed += 1
        return result

    monkeypatch.setattr(mod, "_bulk_file", slow_file)
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: elapsed))
    result = mod._complete_blob_reviews(Path("/tmp"), template, {"head_sha": "test-head"},
                                        lambda _: pytest.fail("no time remains for a batch"),
                                        cap=2, budget_s=3, bulk=True)
    assert visited == list(blobs)[:3]
    assert result["remaining_paths"] == list(blobs)
    assert "close window was exhausted" in result["oversized"]
def test_close_reviews_fourteen_files_in_one_request_and_keeps_receipt_coverage(batch, monkeypatch):
    mod, template, blobs, _ = batch
    monkeypatch.setattr(mod, "_lock_repo", lambda _: Path("/tmp"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: template)
    monkeypatch.setattr(mod, "_agent_author", lambda _: "worker")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "test:reviewer")
    requests = []

    def reviewer(prompt, **kwargs):
        files = _response(mod, prompt)
        requests.append(files)
        return json.dumps({"files": files})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    for _ in range(2):  # an identical retry uses the stored verdicts
        assert mod._complete_push_range_blobs({}, {"id": 1}, cx={"lines": 1}, require_full=True,
                                              cap=mod.CLOSE_BLOBS_PER_WINDOW) is None
    assert len(requests) == 1
    assert {file["path"]: file["blob_sha"] for file in requests[0]} == blobs
    result = _judge(batch, lambda _: pytest.fail("accepted verdicts are reusable"))
    assert mod._bulk_covered_paths(result["bulk_rows"]) == set(blobs)


@pytest.mark.parametrize("invalid", ["missing", "mismatched", "duplicate", "abstain"])
def test_an_incomplete_batch_credits_no_files(batch, invalid):
    mod, template, blobs, _ = batch

    def responder(prompt):
        files = _response(mod, prompt)
        if invalid == "missing":
            files.pop()
        elif invalid == "mismatched":
            files[-1]["blob_sha"] = "f" * 40
        elif invalid == "abstain":
            files[-1]["verdict"] = "ABSTAIN"
        else:
            files.append(files[-1])
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert result["calls"] == 0
    assert set(result["remaining"]) == set(blobs.values())
    assert not result["bulk_rows"]


def test_findings_severity_controls_coverage_even_if_the_batch_mislabels_their_verdict(batch):
    mod, template, blobs, _ = batch

    def responder(prompt):
        files = _response(mod, prompt)
        for file, verdict, severity in zip(files[:2], ("FINDINGS", "CLEAN"), ("low", "high"), strict=True):
            file.update(verdict=verdict, findings=[{"severity": severity, "target": file["path"]}])
        files[2]["verdict"] = "APPROVE"
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert [finding["severity"] for finding in result["blocking"]] == ["high"]
    assert mod._bulk_covered_paths(result["bulk_rows"]) == set(blobs) - {"f01.py"}


def test_a_clean_alias_cannot_erase_a_cross_file_high_finding(batch):
    mod, template, blobs, diffs = batch
    blobs["f01.py"] = blobs["f00.py"]

    def responder(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[{"finding_id": "ADV-0-1", "severity": "high",
                                                       "target": "f01.py:1", "evidence": "failure"}])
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

    assert not _judge(batch, fixed)["remaining"]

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
