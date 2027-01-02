#!/usr/bin/env python3
"""Test receipts: what a pytest run tested, and whether that covers a range about to be committed or pushed.

A gate that wants "the tests passed" used to run the tests itself, so every commit and push queued for a suite. A
RECEIPT is the record a test run leaves behind; a gate reads it and runs nothing.

WRITING (the pytest heartbeat plugin calls `snapshot` before collection and `write_receipt` at session end):
  <state>/test-receipts/<repo_slug>/<utc>-<pid>.json with the HEAD commit and tree, the blob of every path that
  differed from HEAD (staged, unstaged, untracked), the kind (targeted | full), the test files that ran completely,
  counts, exit status, narrowing flags, interpreter, selector rules hash and times. The tree is read before
  collection and again at the end; if a tested path changed in between the receipt says `valid: false`.

  A test command that is not pytest records itself with
  test-receipt-check.py run [--repo DIR] -- <command...>      (exit status of the command)
  It is a FULL run only when the command is the repo's own ops/scripts/test-command.sh without arguments.

READING:
  test-receipt-check.py --scan <state_dir> <repo_slug> <tip> <base> [--repo DIR] [--need-full] [--explain]
  test-receipt-check.py <receipt.json> <tip> <base> [--repo DIR] [--need-full]
Prints `1 <receipt path>` when a receipt covers base..tip (`1 none-needed` when the range needs no test), else
`0 <why the best candidate did not>`. Exit 0 both ways (the answer is the output), 2 on a usage error.

  test-receipt-check.py staged [--repo DIR]
For the commit gate, which runs no tests: PASS_PCT=, MEASURED=1|0 and REASON= lines for the staged tree.

  test-receipt-check.py gate --gate push|close [--repo DIR] --base B --tip T [--waived REASON]
For the push and close gates. Appends one line to <state>/test-receipts/gate-log.jsonl and prints what it found.
A range that touches an always-review path needs a full run. While the gate is in OBSERVE mode (ENFORCE below) it
exits 0 whatever it found and says what it would have refused; in enforce mode an uncovered range exits 1.

A receipt covers a range when ALL hold:
  1. it is valid, exited 0 and counted no failure;
  2. for every path the range changes, the blob at the tip equals the blob the run tested (a rebase that keeps the
     content keeps the receipt; any other content does not);
  3. the selector (test-select.py), asked about the range's paths, answers `targeted` and every test file it
     requires ran completely in that run (a `-k`, `--lf`, `::node` or `-x` run counts only for files it finished);
  4. or, when the selector answers `full-required` or the caller passes --need-full, the receipt is a FULL run and
     either (a) its tree is the tip's tree, or (b) the base moved: the range's blobs equal the tested ones (rule 2)
     and what the base gained since (`git diff recorded_base..base`) holds no always-review path, no test
     infrastructure and no path the range itself changes.
Anything missing, unreadable or unresolvable is a no.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DELETED = "deleted"
KEEP = 300                      # receipts kept per repo; older ones are removed at write time
SCAN = 300                      # newest receipts a scan reads
HERE = Path(__file__).resolve().parent
# Which gates refuse. False = observe: log and say what would be refused, refuse nothing. Flipped in the repo, by a
# reviewed change, once the gate log shows the refusals are right (docs/design/test-receipts.md).
ENFORCE = {"push": False, "close": True}


def _git(repo, *args, stdin=None):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, input=stdin, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {out.stderr.strip() or out.returncode}")
    return out.stdout


def state_dir() -> Path:
    return Path(os.environ.get("STEADFASTE_STATE_DIR") or Path.home() / ".steadfaste-fleet" / "state")


def repo_slug(repo) -> str:
    """Basename of the MAIN checkout (the pre-push gate's convention), so every worktree of a repo shares receipts."""
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    return common.parent.name if common.name == ".git" else common.name


def receipts_dir(slug: str, state: Path | None = None) -> Path:
    return (state or state_dir()) / "test-receipts" / slug


def snapshot(repo) -> dict:
    """What a test run in this tree sees: HEAD, its tree, and the blob of every path that differs from HEAD."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    raw = _git(repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
    dirty: dict[str, str] = {}
    untracked: list[str] = []
    present: list[str] = []
    for entry in [e for e in raw.split("\0") if e]:
        code, path = entry[:2], entry[3:]
        if code == "??":
            untracked.append(path)
        if (Path(repo) / path).is_file():
            present.append(path)
        else:
            dirty[path] = DELETED
    if present:
        hashes = _git(repo, "hash-object", "--stdin-paths", stdin="\n".join(present) + "\n").split()
        dirty.update(dict(zip(present, hashes)))
    return {"head": head, "tree": tree, "dirty": dirty, "untracked": sorted(untracked)}


def changed_during(before: dict, after: dict) -> list[str]:
    """Paths whose tested content changed while the tests ran. A file that only APPEARED untracked during the run is
    not one of them: it is recorded as not tested (it is absent from `before`), so it can never be covered."""
    if before["head"] != after["head"]:
        return ["HEAD"]
    new_untracked = set(after["untracked"]) - set(before["untracked"]) - set(before["dirty"])
    paths = set(before["dirty"]) | (set(after["dirty"]) - new_untracked)
    return sorted(p for p in paths if before["dirty"].get(p) != after["dirty"].get(p))


def _merge_base(repo):
    for ref in ("origin/main", "origin/master", "main", "master"):
        try:
            return _git(repo, "merge-base", ref, "HEAD").strip()
        except RuntimeError:
            continue
    return None


def _rules_hash(repo):
    try:
        return _selector().rules_hash(Path(repo))
    except Exception:
        return None


def write_receipt(repo, before: dict, after: dict, run: dict, state: Path | None = None) -> Path:
    """`run`: kind, files_run_fully, files_partial, counts, exit_status, narrowing, started, finished."""
    slug = repo_slug(repo)
    moved = changed_during(before, after)
    receipt = {
        "schema": 1, "repo_slug": slug, "repo": str(repo),
        "head": before["head"], "tree": before["tree"], "dirty": before["dirty"],
        "base": _merge_base(repo), "valid": not moved, "changed_during_run": moved,
        "interpreter": sys.executable, "rules_hash": _rules_hash(repo), "pid": os.getpid(), **run,
    }
    out = receipts_dir(slug, state)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{os.getpid()}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(receipt, indent=1, sort_keys=True))
    tmp.replace(path)
    for old in sorted(out.glob("*.json"), key=lambda p: p.name)[:-KEEP]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


# ---- reading ----

def _selector():
    spec = importlib.util.spec_from_file_location("fleet_test_select", HERE / "test-select.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _blobs(repo, rev, paths):
    """Read exact object IDs in one Git process. A failed or truncated query cannot prove deletion."""
    paths = list(paths)
    if not paths:
        return {}
    requests = [f"{rev}:{path}" for path in paths]
    if any("\n" in item or "\r" in item for item in requests):
        raise ValueError("invalid Git batch request")
    output = _git(repo, "cat-file", "--batch-check=%(objectname)", stdin="\n".join(requests) + "\n")
    rows = output.split("\n")
    if len(rows) != len(paths) + 1 or rows[-1]:
        raise ValueError("incomplete Git batch response")
    blobs = {}
    for path, request, row in zip(paths, requests, rows):
        if row == f"{request} missing":
            blobs[path] = DELETED
        elif re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", row):
            blobs[path] = row
        else:
            raise ValueError("invalid Git batch response")
    return blobs


def _tested_blobs(repo, rng, head, dirty):
    paths = rng["paths"]
    committed = rng["blobs"] if head == rng["tip"] else _blobs(repo, head, (p for p in paths if p not in dirty))
    return {p: dirty[p] if p in dirty else committed[p] for p in paths}


def range_paths(repo, base, tip) -> list[str]:
    # Two arguments, not `base..tip`: the tip may be a tree (the staged tree of a commit in the making).
    return [p for p in _git(repo, "diff", "--no-renames", "--name-only", base, tip).splitlines() if p]


def always_review(repo) -> list[str] | None:
    """The fleet's always-review path fragments, or None when this repo has no list (rule 4b is then unavailable)."""
    for f in (Path(repo) / "ops/scripts/lib/always-review-paths.txt", HERE / "always-review-paths.txt"):
        if f.is_file():
            return [ln.strip() for ln in f.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    return None


_RANGE: dict = {}


def _range(repo, base, tip) -> dict:
    """What every receipt of a scan is compared with, worked out once: the range's paths, their blobs at the tip,
    the tip's tree and the selector's answer (the selector reads the whole repo, so it must not run per receipt)."""
    key = (str(repo), _git(repo, "rev-parse", "--verify", "--end-of-options", base).strip(),
           _git(repo, "rev-parse", "--verify", "--end-of-options", tip).strip())
    if key not in _RANGE:
        _, base_id, tip_id = key
        paths = range_paths(repo, base_id, tip_id)
        sel = _selector()
        _RANGE.clear()
        _RANGE[key] = {"paths": paths, "blobs": _blobs(repo, tip_id, paths), "sel": sel, "tip": tip_id,
                       "tree": _git(repo, "rev-parse", f"{tip_id}^{{tree}}").strip(),
                       "verdict": sel.select(repo, paths) if paths else None}
    return _RANGE[key]


def covers(receipt, repo, base, tip, need_full=False, *, review=False) -> tuple[bool, str]:
    """(does `receipt` cover base..tip, why or why not). Never raises: an error is a no."""
    try:
        return _covers(receipt, Path(repo), base, tip, need_full, review=review)
    except Exception as exc:  # fail closed
        return False, f"could not verify: {exc}"


def _covers(receipt, repo, base, tip, need_full, *, review=False):
    if not isinstance(receipt, dict) or receipt.get("schema") != 1:
        return False, "not a test receipt"
    if receipt.get("repo_slug") != repo_slug(repo):
        return False, "another repo's receipt"
    if receipt.get("valid") is not True:
        return False, f"the tree changed while the tests ran ({', '.join(receipt.get('changed_during_run') or [])[:120]})"
    counts = receipt.get("counts") or {}
    if receipt.get("exit_status") != 0 or counts.get("fail", 1) != 0:
        return False, f"the run did not pass (exit {receipt.get('exit_status')}, {counts.get('fail')} failed)"
    rng = _range(repo, base, tip)
    paths, sel, verdict = rng["paths"], rng["sel"], rng["verdict"]
    if not paths:
        if not need_full:
            return True, "the range changes no path"
        if receipt.get("kind") == "full" and not receipt.get("dirty") and receipt.get("tree") == rng["tree"]:
            return True, "full run of this exact tree"
        return False, "the gate asked for a full run of this exact tree"
    head, dirty = receipt.get("head"), receipt.get("dirty") or {}
    _git(repo, "cat-file", "-e", f"{head}^{{commit}}")          # the tested commit must still exist to compare with
    tested = _tested_blobs(repo, rng, head, dirty)
    for p in paths:
        if tested[p] != rng["blobs"][p]:
            return False, f"{p} is not the content the run tested"
    # The run also saw content OUTSIDE the range: every uncommitted path, and what the tested commit itself changed
    # since its base. Where the tip does not hold such a path in that form (a helper never committed, a fix left
    # in the tree, a commit dropped or reverted after the run), the tests passed on content the tip lacks, unless
    # no test reads that path at all. With no recorded base (or one that is the tested commit itself, as on a
    # main with no remote), every path that differs from the tip is judged.
    outside = _blobs(repo, rng["tip"], dirty.keys() - rng["blobs"].keys())
    strays = {p for p, blob in outside.items() if dirty[p] != blob}
    differs = set(range_paths(repo, head, tip)) - set(rng["blobs"]) - set(dirty)
    if differs and receipt.get("base") and _git(repo, "rev-parse", receipt["base"]).strip() != head:
        differs &= set(range_paths(repo, receipt["base"], head))
    if strays or differs:
        both = sorted(strays | differs)
        key = ("strays", tuple(both))
        if key not in rng:
            rng[key] = sel.select(repo, both)
        v = rng[key]
        if not (v["verdict"] == "targeted" and not v["test_files"]):
            first = sorted(strays)[0] if strays else sorted(differs)[0]
            return False, (f"the run saw {'uncommitted' if strays else 'committed'} {first}"
                           + (f" and {len(both) - 1} more" if len(both) > 1 else "")
                           + ", which the tip does not hold in that form (commit it, or rerun on the tip with a "
                             "clean tree)")
    ran = set(receipt.get("files_run_fully") or [])
    if review and not need_full:
        if counts.get("pass", 0) < 1:
            return False, "no selected test actually passed"
        if receipt.get("kind") == "full" and not dirty and receipt.get("tree") == rng["tree"]:
            return True, "passing full receipt of the exact tree"
        applicable = set(verdict.get("review_test_files") or [])
        if not applicable and verdict["verdict"] == "full-required":
            return False, "an exact-tree full receipt is required because no focused tests are mapped"
        if applicable & set(receipt.get("files_passed") or []):
            return True, "passing focused tests applicable to the exact review range"
        return False, "no applicable focused test passed for this review range"
    if verdict["verdict"] == "targeted" and not need_full:
        missing = [t for t in verdict["test_files"] if t not in ran]
        if not missing:
            return True, f"targeted: {len(verdict['test_files'])} required test file(s) ran"
        if receipt.get("kind") != "full":
            return False, f"{len(missing)} required test file(s) did not run completely, e.g. {missing[0]}"
        # a full run lists no file when the command was not pytest; it covers under the full-run rules below
    why_full = ("the gate asked for a full run" if need_full else
                (verdict["full_reasons"] or ["the required test files are not listed in this receipt"])[0])
    if receipt.get("kind") != "full":
        return False, f"a full run is needed ({why_full}) and this receipt is a targeted run"
    if not dirty and receipt.get("tree") == rng["tree"]:
        return True, "full run of this exact tree"
    old_base = receipt.get("base")
    if not old_base:
        return False, "full run of another tree, and it recorded no base to compare the move with"
    gained = range_paths(repo, old_base, base)
    review = always_review(repo)
    if review is None:
        return False, "full run of another tree, and this repo has no always-review list to judge the base move"
    for p in gained:
        if p in paths:
            return False, f"the base moved and changed {p}, which this range changes too"
        if sel.is_infra(p):
            return False, f"the base moved and changed test infrastructure ({p})"
        if any(frag in p for frag in review):
            return False, f"the base moved and changed an always-review path ({p})"
    return True, f"full run before a base move of {len(gained)} unrelated path(s)"


NONE_NEEDED = "none-needed"


def needs_no_test(repo, base, tip, *, review=False) -> bool:
    """The selector requires no test file for this range and no full run (a docs change no test reads), or the
    repo has no test file at all (nothing could have been run)."""
    try:
        v = _range(Path(repo), base, tip)["verdict"]
        selected = "review_test_files" if review else "test_files"
        return v is None or v.get("suite_files") == 0 or (v["verdict"] == "targeted" and not v[selected])
    except Exception:
        return False


def touches_always_review(repo, base, tip) -> bool:
    review = always_review(repo) or []
    return any(frag in p for p in _range(Path(repo), base, tip)["paths"] for frag in review)


def scan(state: Path, slug: str, repo, base, tip, need_full=False, *, review=False) -> tuple[Path | str | None, str]:
    """(covering receipt, NONE_NEEDED or None; reason). Newest first; the newest candidate's reason explains a no."""
    custom_review_runner = review and (Path(repo) / "ops/scripts/test-command.sh").is_file()
    if not need_full and not custom_review_runner and needs_no_test(repo, base, tip, review=review):
        return NONE_NEEDED, "the range changes nothing a test reads"
    files = sorted(receipts_dir(slug, state).glob("*.json"), key=lambda p: p.name, reverse=True)[:SCAN]
    first_reason = ""
    for f in files:
        try:
            receipt = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        ok, reason = covers(receipt, repo, base, tip, need_full, review=review)
        if ok:
            return f, reason
        first_reason = first_reason or f"{f.name}: {reason}"
    return None, first_reason or "no test receipt for this repo"


def staged(repo, state: Path | None = None) -> dict:
    """What the commit gate scores: {"pass_pct", "measured", "reason"}. Runs no test. A covering receipt is 100; a
    failed run of exactly this content is its real pass rate; anything else is 100 UNMEASURED, said out loud."""
    state = state or state_dir()
    try:
        repo = Path(repo)
        tree = _git(repo, "write-tree").strip()
        found, reason = scan(state, repo_slug(repo), repo, "HEAD", tree)
        if found:
            return {"pass_pct": 100, "measured": True, "reason": f"{reason} ({found})"}
        rng = _range(repo, "HEAD", tree)
        for f in sorted(receipts_dir(repo_slug(repo), state).glob("*.json"), key=lambda p: p.name, reverse=True)[:SCAN]:
            try:
                rec = json.loads(f.read_text())
                dirty, counts = rec.get("dirty") or {}, rec.get("counts") or {}
                same = rec.get("valid") is True and _tested_blobs(repo, rng, rec["head"], dirty) == rng["blobs"]
                ran = int(counts.get("pass", 0)) + int(counts.get("fail", 0))
                if same and rec.get("exit_status") != 0 and ran:
                    return {"pass_pct": int(counts.get("pass", 0)) * 100 // ran, "measured": True,
                            "reason": f"a run of this content failed {counts.get('fail')} of {ran} tests ({f})"}
            except Exception:
                continue
        return {"pass_pct": 100, "measured": False, "reason": reason}
    except Exception as exc:
        return {"pass_pct": 100, "measured": False, "reason": f"could not read test receipts: {exc}"}


def gate(name: str, repo, base, tip, waived: str = "", state: Path | None = None) -> tuple[int, str]:
    """(exit status, message) for the push or close gate, and one line in the gate log."""
    state = state or state_dir()
    repo = Path(repo)
    entry = {"ts": round(time.time()), "gate": name, "mode": "enforce" if ENFORCE.get(name) else "observe",
             "repo": str(repo), "base": base, "tip": tip}
    try:
        entry["repo_slug"] = slug = repo_slug(repo)
        entry["base"], entry["tip"] = _git(repo, "rev-parse", base).strip(), _git(repo, "rev-parse", tip).strip()
        need_full = touches_always_review(repo, base, tip)
        found, reason = scan(state, slug, repo, base, tip, need_full)
        if not found and need_full and "the gate asked for a full run" in reason:
            reason = reason.replace("the gate asked for a full run", "the range touches an always-review path")
    except Exception as exc:
        found, reason, need_full = None, f"could not verify: {exc}", False
    covered = bool(found)
    if not covered and waived.strip():
        outcome = "waived"
    else:
        outcome = "covered" if covered else ("refused" if ENFORCE.get(name) else "would-refuse")
    entry.update(outcome=outcome, need_full=need_full, receipt=str(found) if found else None, reason=reason,
                 waived=waived.strip() or None)
    try:
        log = state / "test-receipts" / "gate-log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError:
        pass
    runner = "ops/scripts/fleet-test.sh" if (repo / "ops/scripts/fleet-test.sh").is_file() \
        else "~/.steadfaste-fleet/scripts/fleet-test.sh"
    how = runner + (" --full" if need_full or "full run" in reason else "")
    other = ("\n    Tests that are not pytest leave a receipt with: python3 "
             "~/.steadfaste-fleet/scripts/lib/test-receipt-check.py run -- <test command>")
    if outcome == "covered":
        return 0, f"test receipt: {reason}" + ("" if found == NONE_NEEDED else f" ({found})")
    if outcome == "waived":
        return 0, f"test receipt: none covers this range ({reason}); waived: {waived.strip()}"
    if outcome == "refused":
        return 1, (f"no test receipt covers this range: {reason}.\n"
                   f"    Run {how} on the committed tree, then retry. Nothing else needs to change.{other}")
    return 0, (f"[observe] no test receipt covers this range: {reason}.\n"
               f"    Nothing is refused yet. Once this gate enforces, the {name} would stop here; "
               f"run {how} first to see it pass.")


def run_command(repo, cmd: list[str], state: Path | None = None) -> int:
    """Run a test command that is not pytest and leave a receipt for it."""
    repo = Path(_git(repo, "rev-parse", "--show-toplevel").strip())
    before, started = snapshot(repo), time.time()
    status = subprocess.run(cmd, cwd=repo).returncode
    own = (repo / "ops/scripts/test-command.sh").resolve()
    full = len(cmd) == 1 and (repo / cmd[0]).resolve() == own and own.is_file()
    path = write_receipt(repo, before, snapshot(repo), {
        "kind": "full" if full else "targeted", "declared_kind": None, "files_run_fully": [], "files_partial": [],
        "counts": {"pass": 0 if status else 1, "fail": 1 if status else 0, "skip": 0}, "exit_status": status,
        "narrowing": [], "args": cmd, "started": round(started), "finished": round(time.time())}, state)
    print(f"[test-receipt] {path}", file=sys.stderr)
    return status


def _opt(argv: list[str], name: str, default=None):
    if name in argv:
        i = argv.index(name)
        value = argv[i + 1]
        del argv[i:i + 2]
        return value
    return default


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["run"] and "--" in argv:
        cut = argv.index("--")
        head, cmd = argv[1:cut], argv[cut + 1:]
        if cmd:
            return run_command(_opt(head, "--repo", "."), cmd)
    if argv[:1] == ["staged"]:
        res = staged(_opt(argv, "--repo", "."))
        print(f"PASS_PCT={res['pass_pct']}\nMEASURED={1 if res['measured'] else 0}\nREASON={res['reason']}")
        return 0
    if argv[:1] == ["review-gate"]:
        repo = Path(_opt(argv, "--repo", "."))
        base, tip = _opt(argv, "--base"), _opt(argv, "--tip", "HEAD")
        if not base:
            print("could not resolve a committed review range")
            return 2
        found, reason = scan(state_dir(), repo_slug(repo), repo, base, tip,
                             need_full="--need-full" in argv, review=True)
        print(f"{reason} ({found})" if found else reason)
        return 0 if found else 1
    if argv[:1] == ["gate"]:
        name, base, tip = _opt(argv, "--gate"), _opt(argv, "--base"), _opt(argv, "--tip", "HEAD")
        if name in ENFORCE and base:
            status, message = gate(name, _opt(argv, "--repo", "."), base, tip, _opt(argv, "--waived", "") or "")
            print(message)
            return status
        print(__doc__, file=sys.stderr)
        return 2
    need_full = "--need-full" in argv
    explain = "--explain" in argv
    argv = [a for a in argv if a not in ("--need-full", "--explain")]
    repo = "."
    if "--repo" in argv:
        i = argv.index("--repo")
        repo = argv[i + 1]
        del argv[i:i + 2]
    if argv[:1] == ["--scan"] and len(argv) == 5:
        path, reason = scan(Path(argv[1]), argv[2], repo, argv[4], argv[3], need_full)
        print(f"1 {path}" if path else f"0 {reason}")
        if explain and path:
            print(reason)
        return 0
    if len(argv) == 3:
        try:
            receipt = json.loads(Path(argv[0]).read_text())
        except (OSError, ValueError):
            receipt = None
        ok, reason = covers(receipt, repo, argv[2], argv[1], need_full)
        print(f"1 {argv[0]}" if ok else f"0 {reason}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
