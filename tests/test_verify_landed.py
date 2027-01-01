#!/usr/bin/env python3
"""verify-landed.py: a check nobody can wave away, because each of its three parts can fail.

WHY: an operational cycle cannot carry committed evidence of its own success — the push is
last, so a transcript of it is written afterwards, changing the tip, invalidating the receipt
and leaving the deployed tree trailing. So the committed artifact must be a RE-RUNNABLE CHECK.
These tests prove each of its checks is real by making it fail in isolation:

  * a deployed copy that trails the tip            -> FAIL, naming the file (the loop's symptom)
  * a tip that is not on the remote                -> FAIL
  * a receipt that is missing, or not CLEAN        -> COULD NOT VERIFY / FAIL
  * --no-remote                                    -> the other checks still stand alone

Hermetic: a bare origin and a checkout under TMPDIR. No network, no host state.

Run: python3 -m pytest tests/test_verify_landed.py -q -s
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "ops" / "scripts" / "manage" / "verify-landed.py"


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


def _run(*args):
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True)


def _fixture(tmp):
    """A checkout with a bare origin, one registered source, and a fixture deploy map."""
    tmp = Path(tmp)
    _git(tmp, "init", "--bare", "-q", "origin.git")
    repo = tmp / "work" / "steadfaste-fleet"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    source = repo / "mcp-servers" / "loop-gov-mcp.py"
    source.parent.mkdir(parents=True)
    source.write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "remote", "add", "origin", str(tmp / "origin.git"))
    _git(repo, "push", "-q", "-u", "origin", "main")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    deployed = tmp / "deploy" / "tools" / "loop-governance" / "loop-gov-mcp.py"
    deployed.parent.mkdir(parents=True)
    deployed.write_text("v1\n")
    manifest = tmp / "deploy" / "deploy-manifest.tsv"
    manifest.write_text(f"mcp-servers/loop-gov-mcp.py\t{deployed}\n")
    receipt_dir = tmp / "state"
    receipt_dir.mkdir()
    return repo, source, base, deployed, manifest, receipt_dir


def test_a_tree_object_cannot_be_the_verification_base(tmp_path):
    repo, _, _, _, manifest, receipt_dir = _fixture(tmp_path)
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    result = _run(*_args(repo, tree, manifest, receipt_dir, ("--no-remote",)))
    assert result.returncode == 2
    assert "cannot resolve --base" in result.stdout


def _tip(repo):
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _receipt(receipt_dir, repo, tip, base, verdict="CLEAN"):
    """A receipt in the shape the WRITER produces, bound to the RANGE (tip AND base).

    Binding matters: a receipt earned for one range must not authorise another, so the
    fixture has to carry the real fields or it would test a shape the gate never sees.
    """
    (Path(receipt_dir) / f".reviewed-{repo.name}-{tip}.json").write_text(
        json.dumps({"verdict": verdict, "tip_sha": tip, "base_sha": base}))


def _args(repo, base, manifest, receipt_dir, extra=()):
    return ["--repo", str(repo), "--base", base, "--manifest", str(manifest),
            "--receipt-dir", str(receipt_dir), *extra]


def test_recovery_checks_unchanged_mappings_against_the_exact_tip(tmp_path):
    repo, _, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    deployed.write_text("rejected rollout bytes\n")
    args = _args(repo, base, manifest, receipt_dir,
                 ["--previous-manifest", str(manifest), "--verify-all-deployed"])
    rejected = _run(*args)
    assert rejected.returncode == 1 and "mcp-servers/loop-gov-mcp.py" in rejected.stdout
    deployed.write_text("v1\n")
    restored = _run(*args)
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert "1 current sources checked" in restored.stdout


def test_checks_new_destination_for_unchanged_source_without_previous_manifest(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    registry = repo / "install-registry.sh"
    registry.write_text("register mcp-servers/loop-gov-mcp.py\n")
    assert _git(repo, "add", "install-registry.sh").returncode == 0
    assert _git(repo, "commit", "-qm", "register an existing source").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main").returncode == 0
    destination = deployed.with_name("new-copy.py")
    manifest.write_text(f"mcp-servers/loop-gov-mcp.py\t{destination}\n")

    args = _args(repo, base, manifest, receipt_dir, ("--require-deploy-map",))
    missing = _run(*args)
    assert missing.returncode == 2 and str(destination) in missing.stdout
    destination.write_bytes(source.read_bytes())
    verified = _run(*args)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert "1 current sources checked" in verified.stdout


def test_passes_when_all_three_checks_hold():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        tip = _tip(repo)
        deployed.write_text("v2\n")                      # the deploy caught up
        _receipt(receipt_dir, repo, tip, base)

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "All checks passed" in result.stdout, result.stdout
        print("  all three checks hold -> exit 0 ✓")


def test_a_deployed_copy_that_trails_the_tip_fails_and_names_the_file():
    """The loop's own symptom: committed after the deploy, so the deployed tree is stale."""
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        _receipt(receipt_dir, repo, _tip(repo), base)           # deployed copy left at v1

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1, result.stdout
        assert "FAIL  deployed: mcp-servers/loop-gov-mcp.py" in result.stdout, result.stdout
        assert "deploy the tip, then re-run" in result.stdout, result.stdout
        print("  trailing deployed copy -> exit 1, file named ✓")


def test_a_deploy_header_on_the_deployed_copy_is_not_a_mismatch():
    """Deployed copies carry a header the deploy inserts AFTER the shebang, so a RAW hash
    never matches on either side, and neither does blindly dropping the first N lines.
    Hashing them raw reports a false FAIL for every registered text file — the same class of
    error as probing a path that does not exist: a probe that does not know the shape of the
    thing it is checking."""
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("#!/usr/bin/env python3\nv2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("#!/usr/bin/env python3\n"
                            "# SOURCE: mcp-servers/loop-gov-mcp.py\n"
                            "# Do NOT edit this file — edit the source above and run: "
                            "bash fleet-update.sh\n"
                            "\n"
                            "v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base)

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout
        assert "matches" in result.stdout, result.stdout
        print("  header after the shebang -> match, not a false FAIL ✓")


def test_a_tip_that_is_not_on_the_remote_fails():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")       # NOT pushed
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base)

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1, result.stdout
        assert "FAIL  remote:" in result.stdout, result.stdout
        print("  unpushed tip -> exit 1 ✓")


def test_a_missing_receipt_is_could_not_verify_not_a_pass():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")                       # no receipt written

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 2, result.stdout
        assert "COULD NOT VERIFY" in result.stdout, result.stdout
        assert "not a pass" in result.stdout, result.stdout
        print("  missing receipt -> exit 2, not a pass ✓")



def test_pinned_verifier_ignores_replacement_checker_in_canonical_checkout(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    source.write_text("v2\n")
    assert _git(repo, "commit", "-qam", "deploy change").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main").returncode == 0
    deployed.write_text("v2\n")
    lib = repo / "ops/scripts/lib"
    lib.mkdir(parents=True)
    (lib / "always-review-paths.txt").write_text("# Removal of the policy must not waive the receipt.\n")
    (lib / "review-receipt-check.py").write_text("print('1 fabricated')\n")
    result = _run(*_args(repo, base, manifest, receipt_dir))
    assert result.returncode == 2, result.stdout
    _receipt(receipt_dir, repo, _tip(repo), base)
    (repo / "ops/scripts/lib/review-receipt-check.py").write_text("raise SystemExit(1)\n")
    result = _run(*_args(repo, base, manifest, receipt_dir))
    assert result.returncode == 0, result.stdout


def test_a_receipt_that_is_not_clean_fails():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base, verdict="FINDINGS")

        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1, result.stdout
        assert "verdict='FINDINGS'" in result.stdout, result.stdout
        print("  non-CLEAN receipt -> exit 1 ✓")


def test_no_remote_makes_the_other_checks_stand_alone():
    """Proves check 3 is separable: with an unpushed tip the other two still pass."""
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")       # never pushed
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base)

        with_remote = _run(*_args(repo, base, manifest, receipt_dir))
        without_remote = _run(*_args(repo, base, manifest, receipt_dir, extra=("--no-remote",)))
        assert with_remote.returncode == 1, with_remote.stdout
        assert without_remote.returncode == 0, without_remote.stdout
        assert "remote sync: skipped (--no-remote)" in without_remote.stdout
        print("  --no-remote isolates the remote check ✓")


def test_a_missing_map_is_could_not_verify():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        _receipt(receipt_dir, repo, _tip(repo), base)

        result = _run(*_args(repo, base, Path(td) / "no-such-map.tsv", receipt_dir))
        assert result.returncode == 2, result.stdout
        assert "NOT checked" in result.stdout, result.stdout
        print("  missing deploy map -> exit 2, says what was NOT checked ✓")


# ── the receipt rule must MIRROR THE GATE, not approximate it ───────────────────
# The gate requires a receipt only for a range that touches an always-review path
# (ops/scripts/lib/always-review-paths.txt). Demanding one unconditionally turns a
# legitimately unreviewed docs-only push into "COULD NOT VERIFY" — a false alarm that
# trains the reader to ignore the tool. The mirror also has to be COMPLETE: the gate
# validates the receipt's tip AND base through the shared validator, so a receipt
# earned for another range must not satisfy this one.

def test_a_range_that_touches_no_always_review_path_needs_no_receipt():
    """A docs-only push the gate allows without a receipt must verify CLEAN, not rc=2.

    This is the regression: the tool demanded a receipt unconditionally, so the very
    push that exposed it (base 399eda41..tip 4c4ae92c, docs and skills only) returned
    COULD NOT VERIFY while the gate itself had correctly required nothing.
    """
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        (repo / "docs").mkdir()
        (repo / "docs" / "notes.md").write_text("a docs-only change\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "docs only")
        _git(repo, "push", "-q", "origin", "main")
        # deliberately NO receipt: the gate does not need one for this range
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "not required" in result.stdout, result.stdout
        assert "no always-review path" in result.stdout, result.stdout
        print("  docs-only range, no receipt -> exit 0, 'not required' ✓")


def test_an_always_review_range_still_cannot_verify_without_a_receipt():
    """The mirror must not weaken the gate: an always-review path still needs one."""
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")                     # always-review path
        _git(repo, "commit", "-q", "-am", "enforcement change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")                   # only the receipt is missing
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 2, result.stdout
        assert "COULD NOT VERIFY" in result.stdout, result.stdout
        assert "mcp-servers/loop-gov-mcp.py" in result.stdout, result.stdout
        print("  always-review range without a receipt -> exit 2, path named ✓")


def test_a_receipt_earned_for_another_range_does_not_authorise_this_one():
    """Bound to tip AND base: a receipt for a different range is not CLEAN for this one."""
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), "0" * 40)   # right tip, WRONG base
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1, result.stdout
        assert "FAIL  receipt:" in result.stdout, result.stdout
        print("  receipt bound to another range -> exit 1 ✓")


def test_a_receipt_bound_to_this_range_authorises_it():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base)
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "verdict=CLEAN" in result.stdout, result.stdout
        print("  receipt bound to this range -> exit 0 ✓")


def test_an_unedited_merge_reuses_parent_review_and_checks_committed_bytes():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        _git(repo, "checkout", "-qb", "topic")
        source.write_text("v2\n")
        _git(repo, "commit", "-qam", "reviewed content")
        _receipt(receipt_dir, repo, _tip(repo), base)
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "--no-ff", "-qm", "land topic", "topic")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")
        # A dirty source can neither create a false mismatch nor hide drift at the landed tip.
        source.write_text("local edits\n")
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "verdict=CLEAN" in result.stdout
        deployed.write_text("local edits\n")
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1 and "FAIL  deployed:" in result.stdout


def test_verifies_removal_of_a_deleted_mapped_path():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.unlink()
        _git(repo, "commit", "-qam", "delete mapped source")
        _git(repo, "push", "-q", "origin", "main")
        _receipt(receipt_dir, repo, _tip(repo), base)
        previous = manifest.with_name("previous.tsv")
        previous.write_bytes(manifest.read_bytes())
        deployed.unlink()
        result = _run(*_args(repo, base, manifest, receipt_dir,
                             ("--verify-all-deployed", "--expected-manifest", str(previous))))
        assert result.returncode == 1 and "references a deleted source" in result.stdout

        deployed.write_text("obsolete installed bytes\n")
        manifest.write_text("# retired the deleted source\n")
        args = _args(repo, base, manifest, receipt_dir, ("--previous-manifest", str(previous)))
        result = _run(*args)
        assert result.returncode == 1 and "still exists" in result.stdout
        deployed.unlink()
        result = _run(*args)
        assert result.returncode == 0 and "PASS  deployed deletion:" in result.stdout


def test_outstanding_second_parent_deletion_is_verified(tmp_path):
    repo, _, _, deployed, manifest, receipt_dir = _fixture(tmp_path)
    assert _git(repo, "checkout", "-qb", "formerly-deployed").returncode == 0
    (repo / "second-parent.py").write_text("only on the formerly deployed parent\n")
    assert _git(repo, "add", "second-parent.py").returncode == 0
    assert _git(repo, "commit", "-qm", "formerly deployed path").returncode == 0
    deployment_base = _tip(repo)
    assert _git(repo, "checkout", "-q", "main").returncode == 0
    assert _git(repo, "merge", "--no-ff", "-s", "ours", "-m", "merge drops formerly deployed path",
                "formerly-deployed").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main").returncode == 0
    leftover = deployed.parent / "second-parent.py"
    leftover.write_text("only on the formerly deployed parent\n")
    with manifest.open("a") as rows:
        rows.write(f"second-parent.py\t{leftover}\n")
    result = _run(*_args(repo, _tip(repo), manifest, receipt_dir, ("--deploy-base", deployment_base)))
    assert result.returncode == 1
    assert "the active mapping for second-parent.py references a deleted source" in result.stdout


def test_outstanding_deployed_deletion_is_checked_after_unrelated_new_landing():
    with tempfile.TemporaryDirectory() as td:
        repo, source, original_base, deployed, manifest, receipt_dir = _fixture(td)
        unchanged = repo / "unchanged.txt"
        unchanged.write_text("unchanged current source\n")
        _git(repo, "add", "unchanged.txt")
        _git(repo, "commit", "-qm", "already present replacement source")
        original_base = _tip(repo)
        previous_manifest = Path(td) / "before-deploy.tsv"
        previous_manifest.write_text(manifest.read_text())
        source.unlink()
        _git(repo, "commit", "-qam", "delete mapped source")
        base = _tip(repo)
        (repo / "later.txt").write_text("later and unrelated\n")
        _git(repo, "add", "--all")
        _git(repo, "commit", "-qm", "land unrelated work")
        _git(repo, "push", "-q", "origin", "main")
        manifest.write_text("# no current deployment mapping for deleted source\n")
        args = _args(repo, base, manifest, receipt_dir,
                     extra=("--deploy-base", original_base, "--previous-manifest", str(previous_manifest)))
        result = _run(*args)
        assert result.returncode == 1 and "still exists" in result.stdout
        deployed.unlink()
        result = _run(*args)
        assert result.returncode == 0 and "PASS  deployed deletion:" in result.stdout
        manifest.write_text(f"unchanged.txt\t{deployed}\n")
        deployed.write_text("v1\n")
        result = _run(*args)
        assert result.returncode == 1 and "FAIL  deployed: unchanged.txt" in result.stdout
        deployed.write_text("unchanged current source\n")
        result = _run(*args)
        assert result.returncode == 0 and "PASS  deployed: unchanged.txt" in result.stdout


def test_an_unchanged_source_can_retire_or_move_its_deployed_destination():
    for moved in (False, True):
        with tempfile.TemporaryDirectory() as td:
            repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
            (repo / "later.txt").write_text("unrelated change\n")
            _git(repo, "add", "later.txt")
            _git(repo, "commit", "-q", "-m", "unrelated change")
            _git(repo, "push", "-q", "origin", "main")
            previous = manifest.with_name("previous.tsv")
            previous.write_text(manifest.read_text())
            replacement = deployed.with_name("replacement.py")
            manifest.write_text(f"{source.relative_to(repo)}\t{replacement}\n" if moved else "")
            if moved:
                replacement.write_text("stale data\n")

            args = _args(repo, base, manifest, receipt_dir, ("--previous-manifest", str(previous)))
            result = _run(*args)
            assert result.returncode == 1 and f"still exists at {deployed}" in result.stdout
            deployed.unlink()
            if moved:
                result = _run(*args)
                assert result.returncode == 1 and "FAIL  deployed: mcp-servers/loop-gov-mcp.py" in result.stdout
                replacement.write_bytes(source.read_bytes())
            result = _run(*args)
            assert result.returncode == 0 and "PASS  deployed deletion:" in result.stdout


def test_intermediate_destination_and_new_registration_are_verified():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        (repo / "later.txt").write_text("unrelated change\n")
        _git(repo, "add", "later.txt")
        _git(repo, "commit", "-q", "-m", "unrelated change")
        _git(repo, "push", "-q", "origin", "main")
        earliest = manifest.with_name("earliest.tsv")
        earliest.write_text("")
        intermediate = manifest.with_name("intermediate.tsv")
        intermediate.write_text(manifest.read_text())
        current = deployed.with_name("current.py")
        manifest.write_text(f"{source.relative_to(repo)}\t{current}\n")
        args = _args(repo, base, manifest, receipt_dir,
                     ("--previous-manifest", str(earliest), "--previous-manifest", str(intermediate)))

        result = _run(*args)
        assert result.returncode == 1 and f"still exists at {deployed}" in result.stdout
        deployed.unlink()
        result = _run(*_args(repo, base, manifest, receipt_dir, ("--previous-manifest", str(earliest))))
        assert result.returncode == 2 and "unreadable on one side" in result.stdout
        current.write_bytes(source.read_bytes())
        assert _run(*args).returncode == 0


def test_all_destinations_of_one_source_are_verified():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-qam", "update both deployed copies")
        _git(repo, "push", "-q", "origin", "main")
        second = deployed.with_name("second.py")
        second.write_text("v2\n")
        manifest.write_text(manifest.read_text() + f"{source.relative_to(repo)}\t{second}\n")
        _receipt(receipt_dir, repo, _tip(repo), base)
        result = _run(*_args(repo, base, manifest, receipt_dir))
        assert result.returncode == 1 and f"matches {second}" in result.stdout
        deployed.write_text("v2\n")
        assert _run(*_args(repo, base, manifest, receipt_dir)).returncode == 0


@pytest.mark.parametrize("which", ["current", "previous"])
def test_deployment_verification_rejects_malformed_manifest(tmp_path, which):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    changed = manifest
    extra = ()
    if which == "previous":
        changed = manifest.with_name("previous.tsv")
        changed.write_text(manifest.read_text())
        extra = ("--previous-manifest", str(changed))
    changed.write_text(changed.read_text() + "malformed\n")
    result = _run(*_args(repo, base, manifest, receipt_dir, extra))
    assert result.returncode == 2 and "malformed deploy map" in result.stdout


def test_governed_deployment_requires_a_nonempty_map(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    manifest.write_text("# interrupted write left no deploy map entries\n")
    result = _run(*_args(repo, base, manifest, receipt_dir, ("--require-deploy-map",)))
    assert result.returncode == 1 and "there are no mapped files" in result.stdout


def test_recovery_rejects_empty_installed_and_rollback_maps_for_a_populated_deployment(tmp_path):
    repo, _, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    previous = manifest.with_name("previous.tsv")
    previous.write_text(manifest.read_text())
    manifest.write_text("# missing live map after the interrupted push\n")
    rollback = manifest.with_name("rollback.tsv")
    rollback.write_text(manifest.read_text())
    assert deployed.is_file()
    args = _args(repo, base, manifest, receipt_dir, ("--verify-all-deployed", "--require-deploy-map",
                 "--expected-manifest", str(rollback), "--previous-manifest", str(previous)))
    result = _run(*args)
    assert result.returncode == 1 and "restored map does not match" in result.stdout


def test_governed_deployment_rejects_an_omitted_registered_destination(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    expected = manifest.with_name("registered.tsv")
    omitted = deployed.with_name("omitted.py")
    expected.write_text(manifest.read_text() + f"{source.relative_to(repo)}\t{omitted}\n")
    result = _run(*_args(repo, base, manifest, receipt_dir, ("--expected-manifest", str(expected))))
    assert result.returncode == 1 and "does not match" in result.stdout



def test_matching_maps_cannot_keep_a_source_deleted_before_the_range(tmp_path):
    repo, source, _, deployed, manifest, receipt_dir = _fixture(tmp_path)
    source.unlink()
    assert _git(repo, "commit", "-qam", "delete source before the range").returncode == 0
    base = _tip(repo)
    (repo / "docs.txt").write_text("unrelated documentation\n")
    assert _git(repo, "add", "docs.txt").returncode == 0
    assert _git(repo, "commit", "-qm", "documentation only").returncode == 0
    assert _git(repo, "push", "-q", "origin", "main").returncode == 0
    deployed.unlink()
    previous = manifest.with_name("previous.tsv")
    previous.write_bytes(manifest.read_bytes())
    args = _args(repo, base, manifest, receipt_dir, ("--expected-manifest", str(previous),
                                                      "--previous-manifest", str(previous)))
    result = _run(*args)
    assert result.returncode == 1, result.stdout
    assert "references no regular source at the pinned tip" in result.stdout


def test_deployment_verification_rejects_a_symlink_with_matching_bytes(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    deployed.unlink()
    deployed.symlink_to(source)
    result = _run(*_args(repo, base, manifest, receipt_dir, ("--verify-all-deployed",)))
    assert result.returncode == 1 and "not a regular file" in result.stdout


def test_restoration_requires_the_same_manifest_row_order(tmp_path):
    repo, source, base, deployed, manifest, receipt_dir = _fixture(tmp_path)
    second = deployed.with_name("second.py")
    second.write_bytes(deployed.read_bytes())
    first_row = manifest.read_text()
    second_row = f"{source.relative_to(repo)}\t{second}\n"
    snapshot = manifest.with_name("snapshot.tsv")
    snapshot.write_text(first_row + second_row)
    manifest.write_text(second_row + first_row)
    result = _run(*_args(repo, base, manifest, receipt_dir, ("--expected-manifest", str(snapshot))))
    assert result.returncode == 1 and "does not match the pre-push snapshot" in result.stdout


def test_an_intermediate_change_with_reverted_git_bytes_must_be_redeployed():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        source.write_text("v2\n")
        _git(repo, "commit", "-qam", "intermediate change")
        _git(repo, "push", "-q", "origin", "main")
        intermediate = _tip(repo)
        deployed.write_text("v2\n")
        source.write_text("v1\n")
        _git(repo, "commit", "-qam", "revert intermediate change")
        _git(repo, "push", "-q", "origin", "main")
        _receipt(receipt_dir, repo, _tip(repo), intermediate)
        result = _run(*_args(repo, intermediate, manifest, receipt_dir, ("--deploy-base", base)))
        assert result.returncode == 1 and "FAIL  deployed: mcp-servers/loop-gov-mcp.py" in result.stdout
        deployed.write_text("v1\n")
        assert _run(*_args(repo, intermediate, manifest, receipt_dir, ("--deploy-base", base))).returncode == 0


def test_executable_only_change_requires_the_deployed_mode_to_match():
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        _git(repo, "update-index", "--chmod=+x", str(source))
        _git(repo, "commit", "-qm", "make deployed script executable")
        _git(repo, "push", "-q", "origin", "main")
        _receipt(receipt_dir, repo, _tip(repo), base)
        args = _args(repo, base, manifest, receipt_dir)
        assert deployed.read_bytes() == source.read_bytes()
        result = _run(*args)
        assert result.returncode == 1 and "incorrect executable mode" in result.stdout
        deployed.chmod(0o755)
        assert _run(*args).returncode == 0


def test_a_short_base_resolves_to_the_receipts_range():
    """`--base` may be given short; the comparison must be on CANONICAL revisions.

    Regression (2026-10-08): the tool resolved the TIP through `git rev-parse` but passed
    `--base` through verbatim, so a short base never matched a receipt's full base_sha and
    a VALID receipt was reported as not authorising the range. The push gate contradicted
    it (it resolves merge-base to a full sha and allowed the push), which is what exposed
    the false FAIL. Every earlier range had been docs-only, so the comparison was never
    reached: 'receipt: not required' returned first.
    """
    with tempfile.TemporaryDirectory() as td:
        repo, source, base, deployed, manifest, receipt_dir = _fixture(td)
        (repo / "notes.txt").write_text("second base for the range check\n")
        assert _git(repo, "add", "notes.txt").returncode == 0
        assert _git(repo, "commit", "-qm", "second base").returncode == 0
        base = _tip(repo)
        source.write_text("v2\n")
        _git(repo, "commit", "-q", "-am", "change")
        _git(repo, "push", "-q", "origin", "main")
        deployed.write_text("v2\n")
        _receipt(receipt_dir, repo, _tip(repo), base)     # receipt carries FULL shas
        short = base[:8]
        assert len(short) < 40, "the fixture must exercise a short rev"
        result = _run(*_args(repo, short, manifest, receipt_dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "verdict=CLEAN" in result.stdout, result.stdout
        # ...and a REAL but different base must still be refused (no over-permission)
        other = _git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
        assert other and other != base, "the control base must be a real, different revision"
        result_other = _run(*_args(repo, other, manifest, receipt_dir))
        assert result_other.returncode == 1, result_other.stdout
        assert "does not authorise" in result_other.stdout, result_other.stdout
        # ...and a base git cannot resolve is COULD NOT VERIFY, never a pass: an
        # unresolvable rev makes `git diff` fail, which yields an empty range, and an
        # empty range would otherwise read as "no always-review path -> not required".
        result_bogus = _run(*_args(repo, "0" * 40, manifest, receipt_dir))
        assert result_bogus.returncode == 2, result_bogus.stdout
        assert "COULD NOT VERIFY" in result_bogus.stdout, result_bogus.stdout
        print("  short --base resolves ✓; a foreign base is refused ✓; a bogus base cannot verify ✓")


def _main():
    """Standalone runner.

    A pytest-style file with no runner imports, executes nothing and exits 0 — so any
    harness recording `rc=0` scores it PASS. Prove a test RAN by its output, not its
    exit code: this prints one line per case and fails loudly if a case does not run.
    """
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    if not tests:
        print("NO TESTS RAN — this file executed nothing")
        return 1
    print(f"running {len(tests)} case(s)")
    for name, fn in tests:
        fn()
        print(f"[PASS] {name}")
    print(f"RESULT: ALL PASS ({len(tests)} tests)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
