"""Read bounded Git review material without modifying the checkout."""
from __future__ import annotations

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
