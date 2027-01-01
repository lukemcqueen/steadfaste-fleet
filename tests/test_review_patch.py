"""The review reader must never return a partial Git patch."""
import subprocess
import time

import pytest

from fleet_lib.review_patch import ReviewPatchTooLarge, read_git_patch


def test_bounded_reader_returns_complete_patch_or_refuses(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    one = tmp_path / "one.txt"
    two = tmp_path / "two.txt"
    one.write_text("before\n")
    two.write_text("after\n")
    args = ["diff", "--no-index", str(one), str(two)]

    # A nonzero Git exit may still produce patch text. It cannot be admitted.
    with pytest.raises(subprocess.CalledProcessError):
        read_git_patch(tmp_path, args, time.monotonic() + 5, 8192)
    with pytest.raises(ReviewPatchTooLarge):
        read_git_patch(tmp_path, args, time.monotonic() + 5, 10)

    subprocess.run(["git", "-C", str(tmp_path), "add", "one.txt"], check=True)
    one.write_text("complete edited line\n")
    assert "+complete edited line\n" in read_git_patch(tmp_path, ["diff"], time.monotonic() + 5, 8192)
