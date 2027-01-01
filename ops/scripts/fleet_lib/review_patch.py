"""Read and pack bounded Git review material."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import time


class ReviewPatchTooLarge(ValueError):
    pass


def read_git_patch(repo, args, deadline: float, max_bytes: int) -> str:
    """Return complete text or refuse, with the same deadline for read and exit."""
    deadline = min(deadline, time.monotonic() + 15)
    argv = ["git", "-C", str(repo), "--no-replace-objects", *args]
    env = {**os.environ, "LC_ALL": "C"}
    # Git allows the legacy option to override the requested context length.
    env.pop("GIT_DIFF_OPTS", None)

    def time_left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 15)
        return remaining

    output = bytearray()
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(time_left()):
                        raise subprocess.TimeoutExpired(argv, 15)
                    chunk = os.read(proc.stdout.fileno(), min(8192, max_bytes + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > max_bytes:
                        raise ReviewPatchTooLarge()
            if proc.wait(timeout=time_left()) != 0:
                raise subprocess.CalledProcessError(proc.returncode, argv)
        finally:
            if proc.poll() is None:
                proc.kill()
    return output.decode("utf-8")



def pack_review_entries(metadata, candidates, max_files, max_bytes, required_paths):
    """Keep exact entries whole and reject original groups that exceed a request."""
    files, oversized = [], []
    envelope_size = len(json.dumps({**metadata, "files": []}, ensure_ascii=False).encode())
    if required_paths:
        sizes = {entry["path"]: size for entry, size in candidates}
        if len(required_paths) > max_files:
            return [], [f"The original blocking review requires {len(required_paths)} paths, "
                        f"over the {max_files}-path limit. Reduce the range by reverting unrelated "
                        "changes in the original group to the target branch, then rerun focused tests."]
        if required_paths <= sizes.keys():
            required_bytes = envelope_size + sum(sizes[path] for path in required_paths)
            if required_bytes > max_bytes:
                return [], [f"The original blocking review requires {required_bytes} bytes together, "
                            f"over the {max_bytes}-byte batch limit. Reduce the replacement "
                            "patches or revert unrelated changes in the original group to the target branch, "
                            "then rerun focused tests and retry the complete group."]
    material_bytes = envelope_size
    for entry, size in candidates:
        if envelope_size + size > max_bytes:
            oversized.append(f"The review entry for {entry['path']!r} cannot fit in the batch.")
            continue
        if len(files) >= max_files or material_bytes + size > max_bytes:
            break
        material_bytes += size
        files.append(entry)
    return sorted(files, key=lambda file: file["path"]), oversized
