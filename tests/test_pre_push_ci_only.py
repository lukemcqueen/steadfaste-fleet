"""A push of ci/ branches alone skips the push hook's deployed-state checks; nothing else does.

The hook under test is ops/scripts/pre-push-pull (same commit as this file). Its block between
`# BEGIN ci-only-push` and `# END ci-only-push` decides `_CI_ONLY` from the ref lines git hands
the hook; the doctor and the mandatory dogfood are skipped only when it is 1. This test runs that
block itself, as the hook would, against ref lines, so the decision is proved by execution and
the two skips are proved to hang on it and on nothing else.

Approval for the exemption: docs/design/ci-branch-offload-plan.md, open decision 2 (operator,
2026-12-24). It must fail closed: any ref outside refs/heads/ci/, or no readable refs, means the
full checks run.
"""
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops" / "scripts" / "pre-push-pull"
SHA = "1" * 40
ZERO = "0" * 40


def block() -> str:
    src = HOOK.read_text()
    m = re.search(r"# BEGIN ci-only-push\n(.*?)# END ci-only-push", src, re.S)
    assert m, "the ci-only-push block is gone from the push hook"
    return m.group(1)


def ci_only(push_refs: str) -> str:
    script = 'PUSH_REFS="$1"\n' + block() + '\nprintf "%s" "$_CI_ONLY"\n'
    r = subprocess.run(["bash", "-c", script, "bash", push_refs], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def line(remote_ref: str, local_ref: str = "HEAD", local_sha: str = SHA) -> str:
    return f"{local_ref} {local_sha} {remote_ref} {ZERO}"


def test_a_push_of_one_ci_branch_is_ci_only():
    assert ci_only(line("refs/heads/ci/titus/abc123")) == "1"


def test_deleting_a_ci_branch_is_ci_only():
    assert ci_only(line("refs/heads/ci/titus/abc123", "(delete)", ZERO)) == "1"


def test_several_ci_branches_are_ci_only():
    refs = line("refs/heads/ci/titus/a") + "\n" + line("refs/heads/ci/aaron/b")
    assert ci_only(refs) == "1"


@pytest.mark.parametrize(
    "remote_ref",
    [
        "refs/heads/main",
        "refs/heads/ci",            # the bare name, not a branch under it
        "refs/heads/ci/",           # nothing after the slash
        "refs/heads/cix/titus/a",   # only looks like the namespace
        "refs/heads/feature/ci/a",  # ci/ further down
        "refs/tags/ci/v1",          # a tag
        "refs/remotes/origin/ci/a",
        "",                         # git gave no remote ref
    ],
)
def test_known_bad_any_other_ref_gets_the_full_checks(remote_ref: str):
    assert ci_only(line(remote_ref)) == "0"


def test_known_bad_a_ci_branch_pushed_together_with_main_gets_the_full_checks():
    for refs in (
        line("refs/heads/ci/titus/a") + "\n" + line("refs/heads/main", "refs/heads/main"),
        line("refs/heads/main", "refs/heads/main") + "\n" + line("refs/heads/ci/titus/a"),
    ):
        assert ci_only(refs) == "0"


def test_known_bad_no_refs_read_gets_the_full_checks():
    """A push run from a terminal, or one whose refs could not be read, is never exempt."""
    assert ci_only("") == "0"
    assert ci_only("\n\n") == "0"


def test_only_the_doctor_and_the_dogfood_hang_on_it():
    """The flag is read in exactly three places: the note, the doctor and the dogfood. A fourth
    reader would be a new exemption nobody approved; a missing one would bring back the cost."""
    src = HOOK.read_text()
    after = src.split("# END ci-only-push", 1)[1]
    readers = [ln.strip() for ln in after.splitlines() if "_CI_ONLY" in ln]
    assert len(readers) == 3, readers
    assert readers[0] == 'if [[ "$_CI_ONLY" == 1 ]]; then'
    assert readers[1].startswith('if [[ "$_CI_ONLY" != 1 ]] && [[ "$_IS_FLEET" == 1 ]]')
    assert '-f "$FLEET_DOCTOR"' in readers[1]
    assert readers[2].startswith('if [[ "$_CI_ONLY" != 1 ]] && [[ "$_IS_FLEET" == 1 ]]')
    assert '-n "$CHANGED_FILES"' in readers[2]


def test_the_block_sits_before_every_gate_that_could_read_it():
    src = HOOK.read_text()
    assert src.index("# END ci-only-push") < src.index("Governance lock check")
    assert src.count("# BEGIN ci-only-push") == 1
