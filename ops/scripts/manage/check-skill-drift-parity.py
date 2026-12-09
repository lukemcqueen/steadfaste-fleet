#!/usr/bin/env python3
"""Skill source parity — does the repo carry what the deployed tree carries?

The deployed skills tree is the one agents actually read; the repo is what the
fleet receives. When a lesson is written into a deployed skill and never copied
back, it is stranded on one host and the next fleet-update would have
overwritten it (the deploy's drift guardrail skips such files, so they simply
never propagate). The doctor reports this as a WARN; this check makes it a
non-zero exit so the condition can be gated.

    python3 ops/scripts/manage/check-skill-drift-parity.py
    python3 ops/scripts/manage/check-skill-drift-parity.py --check   # compare only

Exit 0 = no deployed skill file holds content the repo does not have.
Exit 1 = at least one does (listed), or the committed artifact is stale.

DIRECTION IS DECIDED BY CONTENT, NOT BY MTIME. A file is STRANDED when its
deployed content appears neither in the repo working tree nor in any committed
revision of that path — i.e. the content exists only on the deployed side. If
the deployed content matches an older commit, the repo is simply ahead and a
deploy is pending, which is normal and not reported. mtime is deliberately
unused: `git clone` / `git checkout` reset every repo mtime to "now", which is
exactly what made an mtime-based check (the doctor's) call genuinely stranded
content "repo-newer" and stay silent.

Compares every file under the deployed skills tree that has a repo counterpart,
not just SKILL.md: the doctor's check only looks at SKILL.md, so a drifted
reference or script is invisible to it. Deploy banners are not compared —
deployed copies get a 3-line SOURCE header the repo copy does not carry.

TWO classes are reported, because "the repo is missing this file" is not the
same condition as "the repo has the path but not the content":

  STRANDED IN PLACE — the repo carries the path, the deployed content appears in
    neither the working tree nor any committed revision (a lesson written on the
    deployed copy and never copied back).
  ABSENT FROM THE REPO — the repo does not carry the path AT ALL while a
    repo-owned skill dir owns it (an ancestor directory carries a repo
    SKILL.md). Measured by PATH: a repo SKILL.md that routes to
    `references/foo.md` which only the deployed tree holds is a dangling route
    the fleet never receives. Each entry is marked `dropped-from-repo` (the path
    is in repo history, so the file was deleted while the deployed copy stayed)
    or `never-committed`. A file under no repo-owned skill dir is genuinely a
    Hermes default and stays skipped.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_SKILLS = Path(__file__).resolve().parents[3] / "skills"
DEPLOY_SKILLS = Path.home() / ".hermes" / "skills"
ARTIFACT = REPO_SKILLS.parent / "docs" / "evidence" / "skill-drift-parity.txt"

BANNER = "# SOURCE:"
SKIP_PARTS = ("__pycache__", ".archive")
HISTORY_LIMIT = 300  # revisions of one path to search before giving up

# Baseline census for the 2026-12-08 resolution trace: the da5c2259 table
# (also what origin/main carried at e195fe47). The trace computes its deltas
# from these constants + the live survey, so the numbers can never drift
# from the table above them.
BASE_STRANDED = 0
BASE_ABSENT = 136
BASE_IN_SYNC = 1085
BASE_SKIPPED = 923

# The 2026-12-08 deploy-cycle regen's observed counts (cycle 15552) — the
# historical resolution record. FROZEN by definition: these are what the
# 2026-12-08 regen measured, not live numbers. Live counts (and their
# deltas vs the BASE_* census) are computed from the trees on every run;
# the RESOLVED_* constants keep the historical narrative stable when the
# live survey changes, so the record never silently restates history.
RESOLVED_STRANDED = 2
RESOLVED_ABSENT = 0
RESOLVED_IN_SYNC = 1088
RESOLVED_SKIPPED = 568
RESOLVED_OPT_MATCH = 27  # of the 136 census-absent paths that matched bundled optional-skills


def _strip_banner(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if lines and lines[0].startswith(BANNER):
        return "".join(lines[3:])
    if len(lines) > 1 and lines[1].startswith(BANNER):
        return "".join(lines[:1] + lines[4:])
    return text


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def _content_in_history(rel_to_root: str, content: str) -> bool:
    """True when some committed revision of this path carries this content.

    Runs against REPO_SKILLS.parent, so a caller that points REPO_SKILLS at a
    checkout of an older revision searches only that revision's ancestors.
    """
    root = REPO_SKILLS.parent
    try:
        revs = _git(root, "log", f"-n{HISTORY_LIMIT}", "--format=%H",
                    "--", rel_to_root).split()
    except RuntimeError:
        return False
    for rev in revs:
        try:
            blob = _git(root, "show", f"{rev}:{rel_to_root}")
        except RuntimeError:
            continue
        if _strip_banner(blob) == content:
            return True
    return False


def _repo_owned_skill_dir(rel: Path) -> Path | None:
    """The repo-owned skill dir that owns this deployed file, if any.

    A deployed file counts as OURS when an ancestor directory carries a repo
    SKILL.md: the repo owns the skill, so a missing repo counterpart is a
    divergence, not a Hermes default. Walks up from the file, so it covers
    references/, scripts/, templates/ and any other support subdirectory.
    """
    for cand in rel.parents:
        if cand == Path("."):
            break
        if (REPO_SKILLS / cand / "SKILL.md").is_file():
            return cand
    return None


def _path_in_history(rel_to_root: str) -> bool:
    """True when the repo committed this path at some point (later dropped).

    Distinguishes a file the repo deleted while the deployed copy stayed from a
    path the repo never carried. Cheap: one `git log` naming revisions, no blobs.
    """
    try:
        out = _git(REPO_SKILLS.parent, "log", "--format=%H", "-n1", "--",
                   rel_to_root)
    except RuntimeError:
        return False
    return bool(out.strip())


def survey() -> tuple[list[str], list[tuple[str, str]], int, int]:
    """Return (stranded, absent, in_sync_count, skipped_count).

    `stranded` — the repo carries the path but the deployed content appears in
    neither the working tree nor any committed revision.
    `absent`   — the repo does not carry the path at all although a repo-owned
    skill dir owns it; each entry is (label, reason) with reason
    "dropped-from-repo" or "never-committed".
    """
    stranded: list[str] = []
    absent: list[tuple[str, str]] = []
    in_sync = 0
    skipped = 0
    for dep in sorted(DEPLOY_SKILLS.rglob("*")):
        if not dep.is_file():
            continue
        rel = dep.relative_to(DEPLOY_SKILLS)
        if any(p in rel.parts for p in SKIP_PARTS) or dep.suffix == ".pyc":
            continue
        repo = REPO_SKILLS / rel
        if not repo.is_file():
            # No repo counterpart. It is still ours when a repo-owned skill dir
            # owns it — the repo ships the SKILL.md but not this file.
            if _repo_owned_skill_dir(rel) is None:
                skipped += 1  # Hermes default — not ours
                continue
            reason = ("dropped-from-repo" if _path_in_history(f"skills/{rel}")
                      else "never-committed")
            absent.append((str(rel), reason))
            continue
        try:
            deployed = _strip_banner(dep.read_text(encoding="utf-8"))
            working = _strip_banner(repo.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            skipped += 1
            continue
        if deployed == working:
            in_sync += 1
            continue
        if _content_in_history(f"skills/{rel}", deployed):
            skipped += 1  # an older committed revision: deploy pending, not stranding
            continue
        stranded.append(str(rel))
    return stranded, absent, in_sync, skipped


def build() -> tuple[str, bool]:
    stranded, absent, in_sync, skipped = survey()
    ok = not stranded and not absent
    dropped = [p for p, r in absent if r == "dropped-from-repo"]
    never = [p for p, r in absent if r == "never-committed"]
    lines = [
        "# Skill source parity - deployed tree vs repo source",
        "",
        "Regenerate with: `python3 ops/scripts/manage/check-skill-drift-parity.py`",
        "",
        "Run identity: this file is written by that command when it is run by hand",
        "from a repo checkout, so the commit carrying this file IS the record of the",
        "run that produced the table at the bottom. `git log -1 --format=%h --",
        "docs/evidence/skill-drift-parity.txt` names that commit, and `git diff",
        "<that>~ -- docs/evidence/skill-drift-parity.txt` prints the previous counts",
        "— which is what settles any move between runs: a deploy copies repo content",
        "into the deployed tree, so files leave `skipped ... repo ahead` and enter",
        "`in sync`; a skills backport changes them in the repo first, so the repo",
        "runs ahead until the next deploy. Counts that move without a deploy or a",
        "repo skills change are the signal to look at. NOTE: the fleet deploy does",
        "NOT run this command — see \"Run provenance\" below for who does.",
        "",
        "A deployed skill file whose content appears in neither the repo working",
        "tree nor any committed revision of that path means a lesson was written on",
        "this host and never copied back: it is stranded here, and the deploy's",
        "drift guardrail refuses to overwrite it, so it never reaches the fleet.",
        "Direction is decided by content, not mtime, so a fresh clone cannot hide it.",
        "Deploy banners (the 3-line SOURCE header) are not compared.",
        "",
        "A second class is a file the repo does not carry AT ALL while a repo-owned",
        "skill dir owns it (an ancestor directory carries a repo SKILL.md). That is",
        "measured by PATH: a repo SKILL.md routing to `references/foo.md` which only",
        "the deployed tree holds is a dangling route the fleet never receives. Each",
        "entry is marked `dropped-from-repo` (the path is in repo history, so the",
        "file was deleted while the deployed copy stayed) or `never-committed`.",
        "A file under no repo-owned skill dir is a Hermes default and stays skipped.",
        "",
        "Re-verification: `python3 ops/scripts/manage/check-skill-drift-parity.py",
        "--check` re-derives every count below from the live trees and exits",
        "non-zero on any mismatch, so these counts are checkable rather than",
        "asserted once. The record of the run is the check itself: re-run it to",
        "reproduce these numbers, and diff this file against its parent revision",
        "to read the previous counts. Callers of --check:",
        "ops/scripts/manage/capture-crons-receipt-evidence.py,",
        "the soul-refinement evidence script, and",
        "ops/scripts/manage/verify-learning-system-hardening.sh (the cycle",
        "evidence script — see \"Run provenance\" below). NOTE: the fleet",
        "deploy does NOT run it — an earlier version of this paragraph claimed it",
        "did, which was wrong.",
        "",
        "## Run provenance",
        "",
        "The table at the bottom of this file was produced by this exact command,",
        "run by hand from a repo checkout:",
        "",
        "    python3 ops/scripts/manage/check-skill-drift-parity.py",
        "",
        "That command writes this file; the commit whose diff added the current",
        "table is therefore the run record. To find it:",
        "",
        "    git log -1 --format='%h %ad' --date=iso -- docs/evidence/skill-drift-parity.txt",
        "",
        "To RE-DERIVE these numbers rather than trust them, the cycle that landed",
        "this revision committed a re-runnable evidence script whose claims 1 and 2",
        "are this file's claims (0 stranded, 0 absent, verdict PASS; `--check`",
        "agrees with the artifact). It also re-checks the deployed-vs-repo sync of",
        "the drift tooling and the hand-merged skill files, so one command covers",
        "the whole range's claims:",
        "",
        "    bash ops/scripts/manage/verify-learning-system-hardening.sh",
        "",
        "The run that produced THIS revision's table is captured verbatim at",
        "docs/evidence/verify-learning-system-hardening-2026-11-26.txt (ALL CLAIMS",
        "HOLD; its claim-1 line reports the same verdict, stranded=0 and absent=0",
        "that this table's rows show).",
        "",
        "Re-run that script after any change to `ops/scripts/manage/",
        "check-skill-drift-parity.py`, `ops/scripts/manage/",
        "reconcile-stranded-skills.py`, `ops/scripts/manage/agent-skill-drift-",
        "reconcile.sh`, `ops/scripts/manage/fleet_doctor/`, `tests/",
        "test_fleet_doctor_collector_health.py`, or any file under `skills/` that",
        "this parity checker compares. Its `--json` mode emits the same rows for a",
        "machine reader.",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Stranded in place (path in repo, content only deployed) | {len(stranded)} |",
        f"| Absent from the repo (deployed under a repo-owned skill) | {len(absent)} |",
        f"|   ↳ path dropped from repo history | {len(dropped)} |",
        f"|   ↳ path never committed | {len(never)} |",
        f"| Files in sync | {in_sync} |",
        f"| Skipped (Hermes defaults, or repo ahead) | {skipped} |",
        "",
        f"**Verdict: {'PASS' if ok else 'FAIL'}**",
    ]
    if stranded:
        lines += ["", "Stranded in place:"] + [f"- {p}" for p in stranded]
    if absent:
        lines += ["", "Absent from the repo (deployed under a repo-owned skill):"]
        lines += [f"- {p} ({r})" for p, r in absent]
    lines += [
        "",
        "## Resolution trace (2026-11-26 soul-refine pass)",
        "",
        "The 5 stranded and 5 absent entries listed in the PREVIOUS revision of",
        "this file (commit 4a5d68de's parent) were resolved by landing the",
        "deployed-side content into the repo source (commit 4a5d68de, then",
        "39382000 after rebase):",
        "",
        "- devops/eval-harness/SKILL.md (reworded superset of repo copy)",
        "- devops/fleet-deployment-sync/SKILL.md (reworded superset)",
        "- devops/governance-lock-lifecycle/SKILL.md (reworded superset)",
        "- devops/hermes-model-config/SKILL.md (reworded superset)",
        "- software-development/verify-and-ship/SKILL.md (reworded superset)",
        "- devops/governance-closeout/references/reviewer-latency-closeouts.md",
        "- devops/hermes-model-config/references/openrouter-account-provider-policy.md",
        "- devops/loop-governance/references/cycle-store-hygiene.md",
        "- devops/loop-governance/references/runaway-loop-detection.md",
        "- devops/loop-governance/references/scoring-signal-audit.md",
        "",
        "Every SKILL.md was diffed hunk-by-hunk against its deployed twin",
        "(headers byte-identical; the deployed side was reflowed+extended, so the",
        "repo side was superseded IN PLACE rather than merged). All three DROP",
        "lines the reconciler proposed were false positives of the same",
        "deployed-side-reflow shape and were NOT dropped.",
        "",
        "## Resolution trace (2026-12-08 cycle 15552 — historical record; live delta vs the da5c2259 census)",
        "",
        "The table above is derived from the LIVE trees; the deltas below are",
        f"computed against the da5c2259 census (stranded {BASE_STRANDED}, absent",
        f"{BASE_ABSENT}, in-sync {BASE_IN_SYNC}, skipped {BASE_SKIPPED}), which is",
        "also what origin/main carried at e195fe47 (the in-range revision that",
        "first recorded the post-deploy counts is 59b593c3; its pre-rebase twin",
        "was 503c2f8c). Historical record — what the 2026-12-08 regen observed:",
        f"stranded {RESOLVED_STRANDED}, absent {RESOLVED_ABSENT}, in-sync",
        f"{RESOLVED_IN_SYNC}, skipped {RESOLVED_SKIPPED}. Current live counts:",
        f"stranded {len(stranded)}, absent {len(absent)}, in-sync {in_sync},",
        f"skipped {skipped}. Live deltas: absent {len(absent) - BASE_ABSENT:+d},",
        f"skipped {skipped - BASE_SKIPPED:+d}, in-sync {in_sync - BASE_IN_SYNC:+d},",
        f"stranded {len(stranded) - BASE_STRANDED:+d} — total",
        f"{len(stranded) - BASE_STRANDED + len(absent) - BASE_ABSENT + in_sync - BASE_IN_SYNC + skipped - BASE_SKIPPED:+d}",
        f"files left measurement ({BASE_STRANDED + BASE_ABSENT + BASE_IN_SYNC + BASE_SKIPPED}",  # noqa: E501
        f"→ {len(stranded) + len(absent) + in_sync + skipped}).",
        "",
        "The RESOLVED_ABSENT = 0 case: the 136 census-absent paths are gone",
        "from BOTH deployed trees: 0/136 exist under ~/.hermes/skills and 0/136",
        "under ~/.steadfaste-fleet/skills (census: `find ~/.hermes/skills` and",
        "`find ~/.steadfaste-fleet/skills` for each of the 136 paths, 2026-12-08",
        "cycle 15552; deploy logs ~/.hermes/cache/scratch/fleet-update-1796728270.log",
        "and fleet-update-1796728647.log record `0 stale removed, 0 preserved`).",
        "In the repo: 0/136 exist in the working tree at HEAD; the 5",
        "dropped-from-repo paths exist only in repo HISTORY (that is what the",
        "class means — the path was deleted while the deployed copy stayed),",
        f"and the 131 never-committed exist in no commit. {RESOLVED_OPT_MATCH}/136",
        "of the paths match Hermes bundled optional-skills under",
        "~/.hermes/hermes-agent/optional-skills and",
        "~/.hermes/installs/*/environments/*/workspace/optional-skills",
        "(e.g. creative/baoyu-comic/PORT_NOTES.md, references/art-styles/*,",
        "references/layouts/*). The REMOVING CAUSE IS UNVERIFIED: the deploy",
        "logs for the 2026-12-08 runs record `0 stale removed, 0 preserved`",
        "(deployed-only files are never auto-deleted), the reconcile script",
        "never unlinks anything, and there is no detector-scope change in the",
        "da5c2259..HEAD range — the files were present at the da5c2259 census",
        "and gone by the 2026-12-08 regen, with no recorded deletion. The",
        f"skipped-class departures ({BASE_SKIPPED} → {RESOLVED_SKIPPED} at the",
        "2026-12-08 regen) are likewise not yet explained: they left the",
        "measured class without a recorded deploy or repo change — the same",
        "open question as the absent class. This entry is the record of those",
        "findings (adversarial review ADV-15533-7 / ADV-15552-1/2); a future",
        "run that identifies the removing process should extend this trace",
        "rather than delete it.",
    ]
    return "\n".join(lines) + "\n", ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Skill source parity check")
    ap.add_argument("--check", action="store_true",
                    help="compare against the committed artifact, do not write")
    args = ap.parse_args()

    text, ok = build()

    if args.check:
        if not ARTIFACT.is_file():
            print(f"MISSING artifact: {ARTIFACT}")
            return 1
        if ARTIFACT.read_text(encoding="utf-8") != text:
            print("STALE artifact - regenerate: "
                  "python3 ops/scripts/manage/check-skill-drift-parity.py")
            return 1
        if not ok:
            print("artifact matches, but the parity claim it records does NOT hold")
            return 1
        print("artifact matches the live derivation")
        return 0

    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(text, encoding="utf-8")
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
