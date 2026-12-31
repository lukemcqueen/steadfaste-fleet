"""A production review batch credits only explicit verdicts for its exact blobs."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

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
    mod._SCHEMA_DONE.clear()
    mod._db().close()

    blobs = {f"f{i:02}.py": f"{i + 1:040x}" for i in range(14)}
    diffs = {path: f"diff for {path}\n+new line\n" for path in blobs}

    def git(_repo, *args):
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "test"
        if args == ("rev-parse", "--short", "HEAD"):
            return "test-head"
        if args[:2] == ("rev-parse", "--verify"):
            head, _, path = args[-1].partition(":")
            assert head == "test-head"
            return blobs[path]
        assert args[:2] == ("--literal-pathspecs", "diff"), args
        assert "test-base..test-head" in args
        return diffs[args[-1]]

    monkeypatch.setattr(mod, "_git_capture", git)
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


def _judge(batch, responder):
    mod, template, _, _ = batch
    return mod._complete_blob_reviews(Path("/tmp"), template, {"head_sha": "test-head"},
                                      responder, cap=mod.CLOSE_BLOBS_PER_WINDOW,
                                      reviewer_label="test:reviewer", bulk=True)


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
    assert mod._blobs_with_covered_verdict(blobs, rules_rev=mod._rules_rev(template)) == set(blobs.values())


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
    assert not mod._blob_verdict_rows(blobs)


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
    assert mod._blobs_with_covered_verdict(blobs, rules_rev=mod._rules_rev(template)) == (
        set(blobs.values()) - {blobs["f01.py"]})


def test_a_clean_alias_cannot_erase_a_cross_file_high_finding(batch):
    mod, template, blobs, _ = batch
    blobs["f01.py"] = blobs["f00.py"]

    def responder(prompt):
        files = _response(mod, prompt)
        files[0].update(verdict="FINDINGS", findings=[{"finding_id": "ADV-0-1", "severity": "high",
                                                       "target": "f01.py:1", "evidence": "failure"}])
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert [finding["finding_id"] for finding in result["blocking"]] == ["ADV-0-1"]
    assert blobs["f00.py"] not in mod._blobs_with_covered_verdict(blobs, rules_rev=mod._rules_rev(template))

def test_never_splits_paths_that_share_one_receipt_sha(batch, monkeypatch):
    mod, template, blobs, diffs = batch
    blobs["f13.py"] = blobs["f00.py"]
    monkeypatch.setattr(mod, "BULK_REVIEW_INPUT_BYTES", 900)
    for path in diffs:
        diffs[path] += "x" * 425

    def responder(prompt):
        files = _response(mod, prompt)
        assert [file["path"] for file in files] == ["f01.py"]
        return json.dumps({"files": files})

    result = _judge(batch, responder)
    assert result["calls"] == 1
    assert "f00.py" in result["oversized"] and "f13.py" in result["oversized"]
    assert blobs["f00.py"] not in mod._blobs_with_covered_verdict(blobs, rules_rev=mod._rules_rev(template))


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
        mod._bulk_blob_reviews(Path("/tmp"), "test-base", "test-head", template, {}, list(blobs.items()),
                               lambda _: pytest.fail("fail before calling the reviewer"))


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
