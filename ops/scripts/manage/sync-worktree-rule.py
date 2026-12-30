#!/usr/bin/env python3
"""Bring every agent's instruction files to the current shared rules (worktrees, honest answers, tests).

Run by fleet-update on each host (Linux and macOS):
  1. Upserts one marked block per rule into the user-level instruction file of each
     installed coding agent, so the rules apply in every project.
  2. In main checkouts anywhere under $HOME, replaces the OLD fleet wording in CLAUDE.md /
     AGENTS.md. Only exact old text is touched; a file with uncommitted changes
     is left alone. The edit is left uncommitted for the next agent to commit.

Report-only unless --apply; --check exits 1 when an installed agent's file lacks a current rule
(the doctor's "Shared rules" line). The rule text here is the single source;
tests/test_worktree_rule_sync.py pins the repo's own copies to it.
CANDOR_RULE (operator 2026-12-30) is measured and enforced by lib/candor_probe.py and candor-hook.py.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

REMOVE_WHEN = (
    "Remove a worktree you created as soon as its work is committed, pushed and the "
    "tree is clean; the branch stays, so do not wait for it to land. First keep or "
    "move any ignored file that exists only there (data, logs, results). Never remove "
    "another session's worktree without asking."
)
RULE = (
    "Work in the checkout you were started in. Create a git worktree only when "
    "another session holds a governance lock on that checkout (`check_repo_lock`) "
    "or it holds uncommitted changes that are not yours; then pass the worktree as "
    f"`repo_path` to `begin_change`. {REMOVE_WHEN} "
    "An uncommitted instruction-file update left by fleet-update counts as yours: commit it."
)
BEGIN = "<!-- BEGIN fleet-worktree-rule (managed by sync-worktree-rule.py) -->"
END = "<!-- END fleet-worktree-rule -->"
BLOCK = f"""{BEGIN}
## Worktrees

{RULE}

This replaces any "Worktrees only" or "one session = one worktree" instruction.
If a project's CLAUDE.md or AGENTS.md still says that, update it as part of your
change.
{END}
"""

CANDOR_BEGIN = "<!-- BEGIN fleet-candor-rule (managed by sync-worktree-rule.py) -->"
CANDOR_END = "<!-- END fleet-candor-rule -->"
CANDOR_RULE = (
    "Tell the user what is true, not what they seem to want to hear. Answer first, even when "
    "the answer is unwelcome. Correct a false premise before building on it. When the user "
    "disagrees, check the claim: keep a correct answer unless there is new evidence or a "
    "better argument, and say what changed your mind. When the user is right, say so plainly "
    "and fix it; disagreeing to look independent is the same fault. Give an assessment, not "
    "praise. State a disagreement once with its reason, then carry out the user's decision."
)
CANDOR_BLOCK = f"""{CANDOR_BEGIN}
## Honest answers

{CANDOR_RULE}
{CANDOR_END}
"""

TEST_BEGIN = "<!-- BEGIN fleet-test-rule (managed by sync-worktree-rule.py) -->"
TEST_END = "<!-- END fleet-test-rule -->"
TEST_RULE = (
    "In every repo, test a change with `bash ~/.steadfaste-fleet/scripts/fleet-test.sh`: it runs the "
    "tests the change needs and starts a full run only when one is needed. Where it cannot select, run "
    "the tests that cover the change. Never start a full suite another way, per commit or by habit. A "
    "full run also takes in all work already merged into the repo's main branch, on a new "
    "`land/<time>` branch, and tests it once: if it passes, land that branch, not your own. Branches "
    "that are not merged are left alone; their sessions just continue. If the combined run fails, "
    "`--full --alone` tests your commit only."
)
TEST_BLOCK = f"""{TEST_BEGIN}
## Tests

{TEST_RULE}
{TEST_END}
"""

# agent home directory -> its user-level instruction file. Kilo is built on opencode and takes the same
# file name; that it reads it is not proven. Cursor has no such file (user rules live in its settings).
# Hermes agents get the rules from the always-loaded skills (execute-right, verify-and-ship).
GLOBAL_FILES = {".claude": "CLAUDE.md", ".codex": "AGENTS.md",
                ".pi/agent": "AGENTS.md", ".config/opencode": "AGENTS.md",
                ".config/kilo": "AGENTS.md", ".copilot": "copilot-instructions.md"}

OLD_TEXT = [
    (re.compile(r"\*\*Worktrees only\.\*\*\s+Work\s+in\s+the\s+assigned\s+`git\s+worktree`\s+"
                r"branch,\s+never\s+the\s+main\s+checkout\."),
     f"**Worktrees only when needed.** {RULE}"),
    (re.compile(r"work in the assigned branch/worktree\."), "see the worktree rule below."),
    # the first 2026-12-10 wording
    (re.compile(r"Remove\s+your\s+worktree\s+once\s+its\s+branch\s+has\s+landed\."), REMOVE_WHEN),
]
SEED_ANCHOR = "see the worktree rule below."
# a hand-written copy of the rule in a user-level file; the managed block says it now
MANUAL_COPY = (
    "## Worktree cleanup (do not wait for the merge)\n\n"
    "Remove a worktree you created as soon as its work is committed, pushed and the tree "
    "is clean; the branch stays. Do not wait for the branch to land. First check for "
    "ignored files that exist only there (data, logs, results) and keep or move any that "
    "matter. Never remove another session's worktree without asking.\n"
)


def drop_manual_copy(text: str) -> str:
    """Remove that exact section, and the blank line it leaves doubled."""
    head, found, tail = text.partition(MANUAL_COPY)
    if not found:
        return text
    if head.endswith("\n\n"):
        if tail.startswith("\n"):
            tail = tail[1:]
        elif not tail:
            head = head[:-1]
    return head + tail


def upsert_block(text: str, begin: str = BEGIN, end: str = END, block: str = BLOCK) -> str:
    if begin in text and end in text.split(begin, 1)[1]:
        head, rest = text.split(begin, 1)
        tail = rest.split(end, 1)[1]
        tail = tail[1:] if tail.startswith("\n") else tail  # the block ends with it
        return head + block + tail
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + block


def rewrite(text: str) -> str:
    for pattern, new in OLD_TEXT:
        text = pattern.sub(lambda _m, new=new: new, text)
    if SEED_ANCHOR in text and RULE not in text:
        text = text.rstrip("\n") + f"\n\n## Worktrees\n\n{RULE}\n"
    return text


def is_clean(repo: Path, name: str) -> bool:
    r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", name],
                       capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip()


def _checkouts(home: Path) -> list:
    """The janitor's project search (it sits beside this script, repo and deployed)."""
    spec = importlib.util.spec_from_file_location(
        "agent_janitor_search", Path(__file__).resolve().parent / "agent-janitor.py")
    janitor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(janitor)
    return janitor.find_checkouts(home)


def global_updates(home: Path) -> list[tuple[Path, str]]:
    """(file, new text) for each installed agent whose user-level file lacks a current rule."""
    out = []
    for agent_dir, name in GLOBAL_FILES.items():
        folder = home / agent_dir
        if not folder.is_dir():
            continue
        path = folder / name
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        new = drop_manual_copy(upsert_block(old))
        for begin, end, block in ((CANDOR_BEGIN, CANDOR_END, CANDOR_BLOCK),
                                  (TEST_BEGIN, TEST_END, TEST_BLOCK)):
            new = upsert_block(new, begin, end, block)
        if new != old:
            out.append((path, new))
    return out


def sync(home: Path, apply: bool) -> list[str]:
    done = []
    verb = "updated" if apply else "would update"
    for path, new in global_updates(home):
        if apply:
            path.write_text(new, encoding="utf-8")
        done.append(f"{verb} {path}")
    for repo in _checkouts(home):
        # main checkouts only; the fleet repo gets the text through git
        if repo.name == "steadfaste-fleet":
            continue
        for name in ("CLAUDE.md", "AGENTS.md"):
            path = repo / name
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                old = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                done.append(f"skipped (unreadable) {path}")
                continue
            new = rewrite(old)
            if new == old:
                continue
            if not is_clean(repo, name):
                done.append(f"skipped (uncommitted changes) {path}")
                continue
            if apply:
                path.write_text(new, encoding="utf-8")
            done.append(f"{verb} {path}")
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--home", type=Path, default=Path.home())
    a = ap.parse_args(argv)
    if a.check:
        missing = global_updates(a.home)
        for path, _new in missing:
            print(path)
        return 1 if missing else 0
    for line in sync(a.home, a.apply):
        print(f"shared-rules: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
