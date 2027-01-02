#!/usr/bin/env python3
"""Does a review receipt authorise THIS range? Print 1 (yes) or 0 (no).

Single implementation shared by the pre-push gate, verify-landed.py and the tests,
so a test cannot pass against logic that differs from what actually gates a push.

Usage: review-receipt-check.py <receipt.json> <tip_sha> <base_sha> [--repo DIR]
       review-receipt-check.py --scan <state_dir> <repo_slug> <tip_sha> <base_sha> [--repo DIR]
       review-receipt-check.py --scan-repo <state_dir> <tip_sha> <base_sha> --repo DIR

`--scan-repo` is `--scan` with the slug worked out here from DIR by `repo_slug`: the
name of the repo's MAIN checkout, the same from it and from any linked worktree. The
close files a receipt under that name and the pre-push hook asks for it by that name
(its `_main_checkout`), so a gate that has only a folder asks this way and cannot ask
for a different name. (2026-12-24: the write gate and the enforcer passed the current
folder's own name, so a push from a linked worktree never found its receipt; the
known-bad cases are in tests/test_write_gate_core.py and
tests/test_push_receipt_authorises.py.)

`--scan` answers the question the PUSH GATES ask — "is there a receipt in the state
dir that authorises the range I am about to push?" — with the same rule as the
single-receipt form. It prints `1 <receipt-path>` on authorisation, or `0`. Both the
pre-push hook and the enforcer's lock carve-out call THIS, so neither can drift into
a weaker version of "covered".

Three ways to authorise, in order (3 is asked by `scan_covering` only, because it needs
more than one receipt):

  1. EXACT (always honoured): the receipt's tip_sha and base_sha equal the query's.
  2. CONTENT COVERAGE (2026-10-09): the receipt's ``reviewed_blobs`` cover every
     blob the queried range changes. This is what survives a REBASE: another
     session rebasing the shared branch rewrites the tip (observed on esther:
     a commit became 120758c2 -> 09d27193 with byte-identical content), which used
     to invalidate a tip-bound receipt and block a push whose content had in fact
     been reviewed. Coverage, not equality — a range that GAINED a file the
     receipt does not cover still refuses (fail-closed), and a receipt with no
     ``reviewed_blobs`` is only ever accepted by rule 1.
  3. UNEDITED MERGE (2026-12-30): the tip is a merge commit that git makes by itself
     from its two parents (`git merge-tree --write-tree` exits 0 and gives exactly the
     tip's tree), and each parent is already on the base's side or is itself authorised
     by rules 1-3 against its own merge-base with the base. This is what lets the last
     session to finish land several reviewed branches together: a file changed on two
     branches has a blob no single receipt lists, yet every line of it was reviewed. An
     edited or conflicted merge, a merge of more than two parents, or one unreviewed
     parent is a no.

Fail-closed by construction: any missing file, unparseable JSON, wrong verdict,
missing value, unresolvable revision, or uncovered blob prints 0. Anything that is
not an explicit, matching CLEAN is a no.
"""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

# Both sides of the comparison use this convention for a path that no longer
# exists at the tip, so a deletion can never read as "covered by an empty value".
DELETED = "deleted"


def range_objects(repo, base, tip, *, timeout=30):
    """Return each path's old and new object IDs and modes from the pinned trees."""
    try:
        diff = subprocess.run(["git", "-C", str(repo), "--no-replace-objects", "diff", "--raw", "-z",
                               "--no-renames", "--no-abbrev", "--ignore-submodules=none",
                               f"{base}..{tip}", "--"],
                              capture_output=True, timeout=timeout)
        if diff.returncode != 0:
            return None
        fields = iter(diff.stdout.split(b"\0")[:-1])
        out = {}
        for header in fields:
            old_mode, new_mode, old_sha, new_sha, _ = header.decode("ascii").split()
            if not old_mode.startswith(":"):
                return None
            path = next(fields).decode("utf-8")
            out[path] = (old_mode[1:], new_mode, old_sha, new_sha if new_mode != "000000" else DELETED)
        return out
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        return None


def range_blobs(repo, base, tip):
    """Return exact tip blobs for all changed paths, including both sides of a rename."""
    objects = range_objects(repo, base, tip)
    return None if objects is None else {path: fields[3] for path, fields in objects.items()}


def _covered(reviewed, queried):
    """Every queried (path, sha) present with the same sha in the receipt."""
    if not isinstance(reviewed, dict) or not queried:
        return False
    for path, sha in queried.items():
        if reviewed.get(path) != sha:
            return False
    return True


def _bulk_versions_current(evidence, blobs):
    """Recheck exact verdict versions in a single read snapshot of the local store."""
    if not isinstance(evidence, dict):
        return False
    database, repo_key, rules_rev = (evidence.get(k) for k in ("database", "repo_key", "rules_rev"))
    diffs, versions = evidence.get("diffs"), evidence.get("versions")
    if (not all(isinstance(value, str) and value for value in (database, repo_key, rules_rev))
            or not isinstance(diffs, dict) or not isinstance(versions, dict)
            or set(diffs) != set(blobs) or set(versions) != set(blobs)):
        return False
    try:
        uri = Path(database).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            conn.execute("BEGIN")
            for path, sha in blobs.items():
                row = conn.execute(
                    "SELECT write_id, verdict FROM bulk_path_reviews WHERE repo_key=? AND path=? AND blob_sha=?"
                    " AND diff_hash=? AND rules_rev=?", (repo_key, path, sha, diffs[path], rules_rev)).fetchone()
                if not versions[path] or row != (versions[path], "CLEAN"):
                    return False
            return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def authorises(receipt, tip, base, queried_blobs=None):
    if not isinstance(receipt, dict):
        return False
    if str(receipt.get("verdict") or "").upper() != "CLEAN":
        return False
    tip = str(tip or "")
    base = str(base or "")
    # An EMPTY sha is not a match, it is a missing value. Without this, a receipt
    # whose base_sha is "" validated against a query whose base is also "" —
    # i.e. it authorised an unbounded, unreviewed range. Only ever compare
    # concrete revisions.
    if not tip or not base:
        return False
    # An EMPTY range (tip == base) is not an authorisation: there is nothing to
    # push, and a hand-written or legacy receipt naming tip==base would otherwise
    # validate by the exact-match rule below and open a lock-free push path. The
    # real writer never mints one — it refuses a range that lists no files — so
    # this only ever refuses the fabricated case (probe ADV-2026-10-10, empty
    # range: got True, want False).
    if tip == base:
        return False
    if "deployment_review" in receipt:
        # Both exact ranges are published together. A superseded verdict in either
        # invalidates the whole release.
        extra = receipt["deployment_review"]
        if not isinstance(extra, dict) or "deployment_review" in extra:
            return False
        for scope in (receipt, extra):
            if (scope.get("verdict") != "CLEAN" or scope.get("review_scope") != "path-and-diff"
                    or scope.get("tip_sha") != tip or not scope.get("base_sha")
                    or not isinstance(scope.get("reviewed_blobs"), dict)
                    or not _bulk_versions_current(scope.get("bulk_verdicts"), scope["reviewed_blobs"])):
                return False
        if receipt["base_sha"] == extra["base_sha"]:
            return False
        if extra["base_sha"] == base:
            receipt = extra
    exact = str(receipt.get("tip_sha") or "") == tip and str(receipt.get("base_sha") or "") == base
    if receipt.get("review_scope") == "path-and-diff":
        # A different base or tip can change the reviewed diff even for an identical blob.
        # A fresh close can reuse the stored verdict when that diff still matches.
        return (exact and _covered(receipt.get("reviewed_blobs"), queried_blobs)
                and set(receipt["reviewed_blobs"]) == set(queried_blobs)
                and _bulk_versions_current(receipt.get("bulk_verdicts"), queried_blobs))
    if "review_scope" in receipt or "bulk_verdicts" in receipt:
        return False
    if exact:
        return True
    # Content coverage — only when the caller could resolve the range's blobs.
    if queried_blobs is None:
        return False
    return _covered(receipt.get("reviewed_blobs"), queried_blobs)


def repo_slug(repo):
    """The name receipts for this repo are filed under: its MAIN checkout's folder name.

    Same rule as `_main_checkout` in ops/scripts/pre-push-pull: when the repo's common
    git dir is `<main>/.git`, the answer is `<main>`'s name, from the main checkout and
    from every linked worktree alike; otherwise (a bare repo, a separate git dir) it is
    the name of the checkout's own top folder. Returns "" when `repo` is no git checkout
    or git cannot be run, and an empty slug authorises nothing in `scan_covering`.
    Reads only; safe to call from any number of processes at once.
    """
    def git(*args):
        r = subprocess.run(["git", "-C", str(repo), "rev-parse", *args],
                           capture_output=True, text=True, timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""

    try:
        common = git("--git-common-dir")
        if not common:
            return ""
        common = (Path(str(repo)) / common).resolve()   # git may answer relative to repo
        if common.name == ".git":
            return common.parent.name
        top = git("--show-toplevel")
        return Path(top).resolve().name if top else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# A landing merges a handful of branches one after another; a longer chain is a no, not a long wait.
MAX_MERGE_DEPTH = 12


def _git_out(repo, *args):
    """The command's output, or None when it fails or cannot run."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "--no-replace-objects", *args],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def unedited_merge_parents(repo, tip):
    """The two parents of a merge commit whose content is git's own merge of them, else None."""
    ids = (_git_out(repo, "rev-list", "--parents", "-n", "1", tip) or "").split()
    if len(ids) != 3:
        return None
    tree = _git_out(repo, "rev-parse", "--verify", "--quiet", f"{tip}^{{tree}}")
    merged = _git_out(repo, "merge-tree", "--write-tree", ids[1], ids[2])   # git < 2.38: an error, so a no
    return ids[1:] if tree and merged == tree else None


def _merge_covered(state_dir, slug, tip, base, repo, depth):
    """Rule 3. (ok, a receipt that covers one of the parents)."""
    parents = unedited_merge_parents(repo, tip) if depth < MAX_MERGE_DEPTH else None
    if not parents:
        return False, None
    found = None
    for parent in parents:
        parent_base = _git_out(repo, "merge-base", base, parent)
        if not parent_base:
            return False, None
        if parent_base == parent:
            continue                      # already on the base's side: nothing new comes in through it
        ok, path = scan_covering(state_dir, slug, parent, parent_base, repo=repo, _depth=depth + 1)
        if not ok:
            return False, None
        found = found or path
    return bool(found), found


def scan_covering(state_dir, slug, tip, base, repo=None, _depth=0):
    """(ok, receipt_path) for the newest receipt in state_dir that authorises tip/base.

    The hook and the enforcer both ask exactly this question, so the scan lives here
    beside the rule. Ordering mirrors the hook's original two-step: the receipt NAMED
    for this tip is tried first (it is the one this close wrote), then the rest
    newest-first — the content-coverage rule is what makes the rest usable after a
    rebase rewrote the tip.

    Fail-closed: a missing/unreadable dir, an unparseable receipt, an unresolvable
    range or an uncovered blob are all "no". Returns (False, None) for every one.
    """
    if not slug or not tip or not base:
        return False, None
    state = Path(state_dir)
    # Prefix match instead of a glob pattern: the slug comes from a repo directory
    # name, so a glob would let a name containing `*`/`?` match ANOTHER repo's
    # receipts. An explicit prefix cannot.
    prefix = f".reviewed-{slug}-"

    def _ours(name):
        # ".reviewed-<slug>-<commit id>.json" and nothing else: what follows the slug must be a
        # commit id, or repo "proj" would also be handed the receipts of repo "proj-tools".
        mid = name[len(prefix):-len(".json")]
        return name.startswith(prefix) and name.endswith(".json") and \
            bool(mid) and all(c in "0123456789abcdef" for c in mid)

    def _mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    try:
        candidates = sorted((p for p in state.iterdir()
                             if _ours(p.name)),
                            key=_mtime, reverse=True)
    except OSError:
        return False, None
    preferred = state / f".reviewed-{slug}-{tip}.json"
    ordered = ([preferred] if preferred.is_file() else []) + \
              [p for p in candidates if p != preferred]
    if not ordered:
        return False, None
    queried = range_blobs(repo, base, tip) if repo else None
    for path in ordered:
        try:
            with open(path) as fh:
                receipt = json.load(fh)
        except (OSError, ValueError):
            continue
        if authorises(receipt, tip, base, queried):
            return True, str(path)
    return _merge_covered(state_dir, slug, tip, base, repo, _depth) if repo else (False, None)


def _split_args(argv):
    """Positionals + optional --repo DIR. Returns (args, repo)."""
    args, repo, i = [], None, 1
    while i < len(argv):
        if argv[i] == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]
            i += 2
            continue
        args.append(argv[i])
        i += 1
    return args, repo


def main(argv):
    args, repo = _split_args(argv)
    if args and args[0] == "--scan":
        rest = args[1:]
        if len(rest) != 4:
            print(0)
            return 0
        ok, path = scan_covering(rest[0], rest[1], rest[2], rest[3], repo=repo)
        print(f"1 {path}" if ok else "0")
        return 0
    if args and args[0] == "--scan-repo":
        rest = args[1:]
        if len(rest) != 3 or not repo:
            print(0)
            return 0
        ok, path = scan_covering(rest[0], repo_slug(repo), rest[1], rest[2], repo=repo)
        print(f"1 {path}" if ok else "0")
        return 0
    if len(args) != 3:
        print(0)
        return 0
    path, tip, base = args[0], args[1], args[2]
    try:
        with open(path) as fh:
            receipt = json.load(fh)
    except (OSError, ValueError):
        print(0)          # missing/unreadable/unparseable is NOT clean
        return 0
    queried = range_blobs(repo, base, tip) if repo else None
    print(1 if authorises(receipt, tip, base, queried) else 0)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
