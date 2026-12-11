#!/usr/bin/env python3
"""pre-push no-verify gate: ANY logged --no-verify commit in the range blocks the push.

No bypass is tolerated — the bypass-debt counter is audit/alerting only and
must not change the verdict (debt 0 and debt 5 both block). The gate block is
extracted LIVE from ops/scripts/pre-push-pull (from its marker to the end of
the enclosing `while read local_ref local_sha remote_ref remote_sha` loop
body) and run under a small harness that sets local_sha/remote_sha.

    python3 -m pytest tests/test_pre_push_no_verify_gate.py -q
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops/scripts/pre-push-pull"
MARKER = "# ── No-verify commit gate"


def extract_gate(text):
    """From the gate marker to just before the column-0 `done` closing the loop."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.strip().startswith(MARKER):
            out = [line]
            for nxt in lines[i + 1:]:
                if nxt.rstrip("\n").split(" ")[0] == "done":
                    return "".join(out)
                out.append(nxt)
    return ""


GATE = extract_gate(HOOK.read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def make_env(tmp_path):
    """A repo with three commits (base, bad, tip) and an isolated HOME; shared with
    tests/test_pipeline_commit_not_logged.py."""
    home = tmp_path / "home"
    (home / ".steadfaste-fleet/state").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    e = dict(os.environ)
    e.update({
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    })

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=e, capture_output=True,
                              text=True, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    shas = []
    for n in range(3):
        (repo / f"f{n}").write_text(f"{n}\n")
        git("add", f"f{n}")
        git("commit", "-q", "-m", f"c{n}")
        shas.append(git("rev-parse", "HEAD"))
    return {"home": home, "repo": repo, "env": e, "base": shas[0],
            "bad": shas[1], "tip": shas[2]}


def write_state(ctx, logged, debt=None):
    state = ctx["home"] / ".steadfaste-fleet/state"
    (state / "no-verify-log.json").write_text(json.dumps(
        [{"timestamp": "2026-12-07T00:00:00Z", "commit": c, "message": "m",
          "type": "no-verify"} for c in logged]))
    if debt is not None:
        (state / "bypass-debt.json").write_text(json.dumps(
            {"consecutive_no_verify": debt, "total_no_verify": debt}))


def run_gate(ctx):
    script = ("set -euo pipefail\n"
              f"local_sha={ctx['tip']}\nremote_sha={ctx['base']}\n"
              "for _once in 1; do\n" + GATE + "done\nexit 0\n")
    return subprocess.run(["bash", "-c", script], cwd=ctx["repo"], env=ctx["env"],
                          capture_output=True, text=True)


def test_gate_extracted_live():
    assert GATE.strip(), "no-verify gate block not found in pre-push-pull"
    assert "no-verify-log.json" in GATE
    assert "exit 1" in GATE
    for phrase in ("tolerated;", "at most 3", "may be used again", "MANDATED"):
        assert phrase not in GATE, phrase


@pytest.mark.parametrize("debt", [0, 5])
def test_logged_no_verify_commit_blocks_whatever_the_debt(env, debt):
    write_state(env, [env["bad"]], debt=debt)
    res = run_gate(env)
    assert res.returncode == 1, (res.stdout, res.stderr)
    assert env["bad"][:10] in res.stdout
    assert "No bypass is tolerated" in res.stdout


def test_logged_no_verify_commit_blocks_without_debt_file(env):
    write_state(env, [env["bad"]])
    res = run_gate(env)
    assert res.returncode == 1, (res.stdout, res.stderr)


def test_clean_range_passes(env):
    write_state(env, ["f" * 40], debt=5)
    res = run_gate(env)
    assert res.returncode == 0, (res.stdout, res.stderr)


# ADV-11598-58: the refusal must not depend on the JSON log being intact.
def test_plain_hash_list_alone_blocks(env):
    state = env["home"] / ".steadfaste-fleet/state"
    (state / "no-verify-commits.txt").write_text(f"{env['bad']} 2026-12-07T00:00:00Z\n")
    res = run_gate(env)
    assert res.returncode == 1, (res.stdout, res.stderr)


def test_corrupt_json_does_not_unblock(env):
    state = env["home"] / ".steadfaste-fleet/state"
    (state / "no-verify-log.json").write_text("{not json")
    (state / "no-verify-commits.txt").write_text(f"{env['bad']} t\n")
    res = run_gate(env)
    assert res.returncode == 1, (res.stdout, res.stderr)


def test_moved_aside_corrupt_log_still_blocks(env):
    state = env["home"] / ".steadfaste-fleet/state"
    (state / "no-verify-log.json.corrupt-20261207T000000Z").write_text(
        '[{"commit": "' + env["bad"] + '"')  # truncated JSON
    res = run_gate(env)
    assert res.returncode == 1, (res.stdout, res.stderr)
