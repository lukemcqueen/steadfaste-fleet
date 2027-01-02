#!/usr/bin/env python3
"""test-select.py: which tests does this change need? (operator 2026-12-24: smaller test runs by default; a full
run is not needed for every commit or push).

Deterministic, repo-agnostic, no model and no network. Given a git checkout it lists the changed paths, picks the
test files that cover them, gives the reason for each, and returns one of two verdicts:

  targeted       run exactly these test files
  full-required  the selection cannot be trusted for this change; run the whole suite (reasons are listed)

CHANGED PATHS   <merge-base of --base and HEAD>..HEAD, plus staged, unstaged and untracked files (or --paths).

SELECTION, in order, every rule adding to the set:
  1. a changed test file selects itself;
  2. reference index: every test file whose text names the changed file's repo path, its basename, or (Python) imports
     its module stem;
  3. one import hop (Python): a non-test Python file that imports the changed file counts as changed for rule 2;
  4. the repo's own ops/test-map.txt (optional): `glob -> test files` lines, and `always: test files` lines whose
     tests run with every targeted selection (a small set of contract tests; budget ALWAYS_BUDGET_S).

FULL-REQUIRED when
  a. a changed path is test infrastructure (conftest.py, pytest.ini, tests/plugins/, requirements files,
     ops/test-map.txt, this selector, heavy-slot.py): it changes how every test runs;
  b. a changed code file is named by no test and has no map entry: nothing shows it is covered;
  c. the selection is estimated at more than FULL_FRACTION of the suite: a full run costs little more and proves more.

Documentation and other non-code files never force a full run; they still select the tests that name them.

ESTIMATES come from the heartbeat plugin's per-test durations (.pytest_durations.json; in a worktree, the main
checkout's copy). Without that history the share of test files is used instead.

USAGE
  test-select.py [--repo DIR] [--base REF] [--paths P ...] [--json] [--json-file FILE]
  test-select.py --check-map [--repo DIR]      exit 1 when ops/test-map.txt names a missing file or breaks its budget
  test-select.py --rules-hash [--repo DIR]     the hash a test receipt records (selector source + test map)

EXIT 0 targeted (also: nothing to run), 3 full-required, 2 usage or git error.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path

HUB_TESTS = 20                 # a consumer named by more test files than this is a hub (an installer, a doctor, a
                               # server that lists many files): it is followed only when it really loads the file
MAX_SOURCE_BYTES = 1_000_000   # a larger file is data, not a consumer worth reading
FULL_FRACTION = 0.40      # a selection estimated above this share of the suite becomes full-required
ALWAYS_BUDGET_S = 30      # the map's `always:` tests must fit in this many seconds (recorded durations)
QUICK_SECONDS = 120       # the quick lane's estimate limit (heavy-slot.py); reported as a hint only
MAP_FILE = "ops/test-map.txt"

# Paths that change how every test runs. Basenames, then path prefixes.
INFRA_BASENAMES = {"conftest.py", "pytest.ini", "tox.ini", "test-select.py", "heavy-slot.py"}
INFRA_PREFIXES = ("tests/plugins/",)
INFRA_EXACT = {MAP_FILE}
_REQ_RE = re.compile(r"^requirements[\w.-]*\.txt$")

# Extensions that are never code: a change to one never forces a full run by rule b.
NON_CODE_EXT = {".md", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".csv", ".tsv",
                ".ico", ".webp", ".lock", ".log", ".html", ".css"}
NON_CODE_BASENAMES = {"LICENSE", "VERSION", "CHANGELOG", ".gitignore", ".gitattributes", "CODEOWNERS"}


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip() or out.returncode}")
    return out.stdout


def repo_root(path: Path) -> Path:
    return Path(_git(path, "rev-parse", "--show-toplevel").strip())


def resolve_base(repo: Path, base: str | None) -> str | None:
    for ref in ([base] if base else ["origin/main", "origin/master", "main", "master"]):
        try:
            return _git(repo, "merge-base", ref, "HEAD").strip()
        except RuntimeError:
            if base:
                raise
    return None


def changed_paths(repo: Path, base: str | None) -> list[str]:
    """Committed since the merge base, staged, unstaged and untracked: everything a test run in this tree sees."""
    paths: set[str] = set()
    mb = resolve_base(repo, base)
    if mb:
        paths.update(_git(repo, "diff", "--no-renames", "--name-only", f"{mb}..HEAD").splitlines())
    paths.update(_git(repo, "diff", "--no-renames", "--name-only", "HEAD").splitlines())
    paths.update(_git(repo, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(p for p in paths if p)


def all_files(repo: Path) -> list[str]:
    files = set(_git(repo, "ls-files").splitlines())
    files.update(_git(repo, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(f for f in files if f and (repo / f).is_file())


def _testpaths(repo: Path) -> list[str]:
    """`testpaths` from pytest.ini (the only place this fleet's repos set it); empty means the whole repo."""
    ini = repo / "pytest.ini"
    if ini.is_file():
        m = re.search(r"^testpaths\s*=\s*(.+(?:\n[ \t]+\S.*)*)", ini.read_text(errors="replace"), re.M)
        if m:
            return [p.strip().rstrip("/") + "/" for p in m.group(1).split()]
    return []


def is_test_file(path: str, testpaths: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    if not (name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))):
        return False
    return not testpaths or any(path.startswith(tp) for tp in testpaths)


def is_infra(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (name in INFRA_BASENAMES or path in INFRA_EXACT or bool(_REQ_RE.match(name))
            or any(path.startswith(p) for p in INFRA_PREFIXES))


def is_code(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name in NON_CODE_BASENAMES:
        return False
    return os.path.splitext(name)[1].lower() not in NON_CODE_EXT


def _terms(path: str, shared_name: bool = False) -> tuple[list[re.Pattern], re.Pattern | None]:
    """(text patterns, import pattern) that count as a test naming `path`. `shared_name`: another file in the repo
    has the same basename and this one is not code (README.md), so only `parent/basename` counts."""
    name = path.rsplit("/", 1)[-1]
    parent = path.rsplit("/", 2)[-2] if "/" in path else ""
    if name == "__init__.py" or (shared_name and not is_code(path)):  # the bare name says nothing
        text = [re.compile(r"(?<![\w-])" + re.escape(f"{parent}/{name}"))] if parent else []
        stem = parent if name == "__init__.py" else ""
    else:
        # the basename, not as the tail of a longer name (`x-heavy-slot.py`, `test_heavy_slot.py` do not count)
        text = [re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])")]
        stem = name[:-3] if name.endswith(".py") else ""
    imp = None
    if stem and re.fullmatch(r"[A-Za-z_]\w*", stem):
        imp = re.compile(r"^[ \t]*(?:from|import)[ \t][^\n#]*\b" + re.escape(stem) + r"\b", re.M)
    return text, imp


def _key(path: str) -> str:
    """A plain string every pattern that names `path` contains: the stem of a Python file (an import has no `.py`),
    the package directory of an __init__.py, else the basename."""
    name = path.rsplit("/", 1)[-1]
    if name == "__init__.py":
        return path.rsplit("/", 2)[-2] if "/" in path else name
    return name[:-3] if name.endswith(".py") else name


def _names(text: str, path: str, shared_name: bool = False) -> bool:
    pats, imp = _terms(path, shared_name)
    return any(p.search(text) for p in pats) or bool(imp and imp.search(text))


_LOADERS = r"(?:spec_from_file_location|SourceFileLoader|run_path|runpy|importlib)"


def _loads(text: str, path: str) -> bool:
    """`text` loads `path` as code (not merely lists it): a Python import, a shell `source`/`.`, or a load by path."""
    name = re.escape(path.rsplit("/", 1)[-1])
    _, imp = _terms(path)
    if imp and imp.search(text):
        return True
    return bool(re.search(rf"^[ \t]*(?:source|\.)[ \t]+[^\n#]*(?<![\w-]){name}(?![\w-])", text, re.M)
                or re.search(rf"^[^\n#]*{_LOADERS}[^\n]*(?<![\w-]){name}(?![\w-])", text, re.M))


def _exact_paths(text: str, name: str, same_name: list[str]) -> set[str]:
    """Resolve each path token to a unique suffix or longest prefixed path, once per basename."""
    matches = set()
    if name not in text:
        return matches
    for m in re.finditer(r"[\w./-]*(?<![\w-])" + re.escape(name) + r"(?![\w-])", text):
        token = m.group(0)
        while token.startswith("./"):
            token = token[2:]
        if "/" not in token:
            continue                                    # the bare name: the caller decides what that is worth
        fits = [f for f in same_name if f == token or f.endswith("/" + token)]      # the token is a path suffix
        if not fits:                                                               # ...or a longer, prefixed path
            longer = [f for f in same_name if token.endswith("/" + f)]
            fits = [f for f in longer if len(f) == max(map(len, longer))]
        if len(fits) == 1:
            matches.add(fits[0])
    return matches


def _names_exactly(text: str, path: str, same_name: list[str], matches: set[str] | None = None) -> bool:
    """A qualified Python import also counts when only one file shares the parent and basename."""
    name = path.rsplit("/", 1)[-1]
    if path in (matches if matches is not None else _exact_paths(text, name, same_name)):
        return True
    if "/" not in path:
        return False
    parent = path.rsplit("/", 2)[-2]
    stem = name[:-3] if name.endswith(".py") else ""
    if (stem and re.fullmatch(r"[A-Za-z_]\w*", stem) and re.fullmatch(r"[A-Za-z_]\w*", parent)
            and [f for f in same_name if f == f"{parent}/{name}" or f.endswith(f"/{parent}/{name}")] == [path]):
        return bool(re.search(rf"\b{parent}\.{stem}\b", text)
                    or re.search(rf"^[ \t]*from[ \t]+[\w.]*\b{parent}[ \t]+import[ \t][^\n#]*\b{stem}\b", text, re.M))
    return False


def load_map(repo: Path) -> tuple[list[tuple[str, list[str]]], list[str], str]:
    """(glob rules, always list, raw text). Lines: `glob -> tests...`, `always: tests...`; `#` comments."""
    path = repo / MAP_FILE
    if not path.is_file():
        return [], [], ""
    raw = path.read_text(errors="replace")
    rules, always = [], []
    for line in raw.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("always:"):
            always += line[len("always:"):].split()
        elif "->" in line:
            glob, tests = line.split("->", 1)
            rules.append((glob.strip(), tests.split()))
    return rules, always, raw


def rules_hash(repo: Path) -> str:
    h = hashlib.sha256(Path(__file__).read_bytes())
    h.update(load_map(repo)[2].encode())
    return h.hexdigest()[:16]


def load_durations(repo: Path) -> dict[str, float]:
    """Seconds per test FILE from the heartbeat plugin's history; a worktree falls back to the main checkout's."""
    candidates = []
    if os.environ.get("STEADFASTE_PROGRESS_HISTORY"):
        candidates.append(Path(os.environ["STEADFASTE_PROGRESS_HISTORY"]))
    candidates.append(repo / ".pytest_durations.json")
    try:
        common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        candidates.append(common.parent / ".pytest_durations.json")
    except RuntimeError:
        pass
    for c in candidates:
        try:
            data = json.loads(c.read_text())
        except (OSError, ValueError):
            continue
        per_file: dict[str, float] = {}
        for nodeid, seconds in data.items():
            if isinstance(seconds, (int, float)):
                f = nodeid.split("::", 1)[0]
                per_file[f] = per_file.get(f, 0.0) + seconds
        if per_file:
            return per_file
    return {}


def estimate(files: list[str], durations: dict[str, float]) -> float | None:
    """Seconds for `files`, or None when there is no history. A file without history counts as the median file."""
    if not durations:
        return None
    med = statistics.median(durations.values())
    return sum(durations.get(f, med) for f in files)


def select(repo: Path, changed: list[str], files: list[str] | None = None,
           durations: dict[str, float] | None = None, extra_full: list[str] | None = None) -> dict:
    files = all_files(repo) if files is None else files
    durations = load_durations(repo) if durations is None else durations
    testpaths = _testpaths(repo)
    tests = [f for f in files if is_test_file(f, testpaths)]
    test_set = set(tests)
    rules, always, _ = load_map(repo)

    def read(f: str) -> str:
        try:
            return (repo / f).read_text(errors="replace")
        except OSError:
            return ""

    test_text = {t: read(t) for t in tests}
    source_text: dict[str, str] = {}

    def sources() -> dict[str, str]:
        """Text of every non-test code file, read once and only when a changed code file needs the hop."""
        if not source_text:
            for f in files:
                if f in test_set or not is_code(f) or is_infra(f):
                    continue
                try:
                    if (repo / f).stat().st_size > MAX_SOURCE_BYTES:
                        continue
                    raw = (repo / f).read_bytes()
                except OSError:
                    continue
                if b"\0" not in raw[:2048]:
                    source_text[f] = raw.decode("utf-8", "replace")
        return source_text
    selected: dict[str, list[str]] = {}
    full: list[str] = list(extra_full or [])
    hubs: dict[str, int] = {}
    by_basename: dict[str, list[str]] = {}
    for f in files:
        by_basename.setdefault(f.rsplit("/", 1)[-1], []).append(f)

    def add(test: str, reason: str) -> None:
        reasons = selected.setdefault(test, [])
        if reason not in reasons:
            reasons.append(reason)

    # A deleted path changes the ambiguity group, and Python imports still
    # need a path-specific parent check.
    candidates: dict[str, dict[str, str]] = {}
    exact_paths: dict[tuple[str, str], set[str]] = {}
    present = set(files)

    def names(source: str, text: str, path: str) -> tuple[bool, bool]:
        """(text names `path`, and it is certain which file is meant). With a/utils.py and b/utils.py a bare
        `utils.py` or `import utils` still selects the test, but does not prove that b/utils.py is covered."""
        name = path.rsplit("/", 1)[-1]
        group = by_basename.get(name, [])
        if path not in present:
            group = group + [path]  # A deleted file is still one of them.
        shared = len(group) > 1
        matches = None
        if shared and path in present:
            key = (source, name)
            if key not in exact_paths:
                exact_paths[key] = _exact_paths(text, name, group)
            matches = exact_paths[key]
        if _names_exactly(text, path, group, matches):
            return True, True
        if _names(text, path, shared):
            return True, not shared
        return False, False

    ref_cache: dict[str, list[tuple[str, bool]]] = {}

    def referencing(path: str) -> list[tuple[str, bool]]:
        if path not in ref_cache:
            ref_cache[path] = _referencing(path)
        return ref_cache[path]

    def _referencing(path: str) -> list[tuple[str, bool]]:
        out = []
        key = _key(path)
        for t, text in test_text.items():
            if t != path and key in text:
                hit, exact = names(t, text, path)
                if hit:
                    out.append((t, exact))
        return out

    # A corpus can change thousands of files with keys like 001.json through
    # 150.json. Search for their common suffix once per source, then check
    # the complete literal at each occurrence, including overlapping hits.
    groups: dict[tuple[int, str], set[str]] = {}
    for path in changed:
        if is_code(path) and path not in test_set and not is_infra(path):
            key = _key(path)
            groups.setdefault((len(key), key[-4:]), set()).add(key)

    def source_candidates(key: str) -> dict[str, str]:
        if key not in candidates:
            width, suffix = len(key), key[-4:]
            keys = groups[width, suffix]
            if len(keys) == 1:
                candidates[key] = {src: text for src, text in sources().items() if key in text}
            else:
                for item in keys:
                    candidates[item] = {}
                for src, text in sources().items():
                    pos = text.find(suffix)
                    while pos != -1:
                        end = pos + len(suffix)
                        if end >= width and (item := text[end - width:end]) in keys:
                            candidates[item][src] = text
                        pos = text.find(suffix, pos + 1)
        return candidates[key]

    for path in changed:
        if is_infra(path):
            full.append(f"{path}: test infrastructure, it changes how every test runs")
            continue
        covered = False
        if path in test_set:
            add(path, "changed test file")
            covered = True
        elif is_test_file(path, testpaths):
            covered = True  # a deleted test file: nothing to run for it
        for t, exact in referencing(path):
            add(t, f"names {path}")
            covered = covered or exact
        if is_code(path) and path not in test_set:
            # one hop: a code file (Python or not, imported or loaded by path) that names the changed file is a
            # consumer, and the tests that name the consumer run too
            for src, text in source_candidates(_key(path)).items():
                if src == path:
                    continue
                hit, link_exact = names(src, text, path)
                if hit:
                    refs = referencing(src)
                    if len(refs) > HUB_TESTS and not _loads(text, path):
                        hubs.setdefault(src, len(refs))   # it lists the file; its tests are not this file's tests
                        continue
                    for t, exact in refs:
                        add(t, f"names {src}, which uses {path}")
                        covered = covered or (link_exact and exact)   # both links must be unambiguous
        for glob, mapped in rules:
            if fnmatch.fnmatch(path, glob):
                stale = [t for t in mapped if t not in test_set]
                if stale:
                    full.append(f"{path}: {MAP_FILE} maps it ({glob}) to {', '.join(stale)}, which is not a test file here")
                else:
                    covered = True  # the repo's owner mapped it, even to an empty list
                for t in mapped:
                    if t in test_set:
                        add(t, f"{MAP_FILE}: {glob}")
        if not covered and is_code(path):
            full.append(f"{path}: no test names it and {MAP_FILE} has no entry for it")

    if selected or (changed and not full):
        for t in always:
            if t in test_set:
                add(t, f"{MAP_FILE}: always")

    chosen = sorted(selected)
    review_tests = sorted(set(chosen) & set(changed))
    if not review_tests and chosen:
        review_tests = [test for test in chosen if any(reason != f"{MAP_FILE}: always" for reason in selected[test])][:1]
    est, suite = estimate(chosen, durations), estimate(tests, durations)
    if est is not None and suite:
        share, basis = est / suite, "recorded durations"
    else:
        share, basis = (len(chosen) / len(tests) if tests else 0.0), "share of test files (no recorded durations)"
    if chosen and share > FULL_FRACTION:
        full.append(f"the selection is {share:.0%} of the suite by {basis}, over the {FULL_FRACTION:.0%} limit")

    return {
        "verdict": "full-required" if full else "targeted",
        "full_reasons": full,
        "changed": changed,
        "tests": [{"file": t, "reasons": selected[t]} for t in chosen],
        "test_files": chosen,
        "review_test_files": review_tests[:8],
        "hubs_not_followed": [{"file": h, "tests": n} for h, n in sorted(hubs.items())],
        "suite_files": len(tests),
        "estimate_s": None if est is None else round(est, 1),
        "suite_estimate_s": None if suite is None else round(suite, 1),
        "share": round(share, 4),
        "estimate_basis": basis,
        "lane_hint": "quick" if est is not None and est <= QUICK_SECONDS else "long",
        "rules_hash": rules_hash(repo),
    }


def check_map(repo: Path) -> list[str]:
    """Problems with ops/test-map.txt: a named test file that does not exist, or an `always:` list over budget."""
    rules, always, raw = load_map(repo)
    if not raw:
        return []
    problems = []
    named = [(t, glob) for glob, ts in rules for t in ts] + [(t, "always") for t in always]
    for t, where in named:
        if not (repo / t).is_file():
            problems.append(f"{MAP_FILE}: {where} names {t}, which does not exist")
    est = estimate(always, load_durations(repo))
    if always and est is not None and est > ALWAYS_BUDGET_S:
        problems.append(f"{MAP_FILE}: the always list is estimated at {est:.0f} s, over its {ALWAYS_BUDGET_S} s budget")
    return problems


def render(result: dict, *, summary: bool = False) -> str:
    lines = [f"changed paths: {len(result['changed'])}"]
    if result["verdict"] == "full-required":
        lines.append("verdict: FULL RUN REQUIRED")
        lines += [f"  - {r}" for r in result["full_reasons"]]
    else:
        est = result["estimate_s"]
        lines.append(f"verdict: targeted, {len(result['test_files'])} of {result['suite_files']} test files"
                     + (f", estimated {est:.0f} s ({result['lane_hint']} lane)" if est is not None else ""))
    if summary:
        if result["verdict"] == "targeted" and not result["tests"]:
            lines.append("  nothing to run: no changed path needs a test")
        return "\n".join(lines)
    for t in result["tests"]:
        lines.append(f"  {t['file']}  [{'; '.join(t['reasons'][:3])}{' ...' if len(t['reasons']) > 3 else ''}]")
    for h in result.get("hubs_not_followed", []):
        lines.append(f"  not followed: {h['file']} mentions a changed file without loading it and is named by "
                     f"{h['tests']} test files (add a line to {MAP_FILE} if its tests cover the change)")
    if result["verdict"] == "targeted" and not result["tests"]:
        lines.append("  nothing to run: no changed path needs a test")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Select the tests a change needs.")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base", help="ref to diff from (default: origin/main, origin/master, main, master)")
    ap.add_argument("--paths", nargs="*", help="use these changed paths and skip git diff")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--summary", action="store_true", help="omit individual test paths from text output")
    ap.add_argument("--json-file", help="also write the JSON result here (the text still goes to stdout)")
    ap.add_argument("--check-map", action="store_true")
    ap.add_argument("--rules-hash", action="store_true")
    args = ap.parse_args(argv)
    try:
        repo = repo_root(Path(args.repo))
        if args.rules_hash:
            print(rules_hash(repo))
            return 0
        if args.check_map:
            problems = check_map(repo)
            print("\n".join(problems) if problems else f"{MAP_FILE}: ok")
            return 1 if problems else 0
        extra = []
        if args.paths is not None:
            changed = sorted(set(args.paths))
        else:
            changed = changed_paths(repo, args.base)
            if resolve_base(repo, args.base) is None:
                extra.append("no base to compare with (none of origin/main, origin/master, main, master exists): "
                             "the committed changes are unknown; pass --base REF")
        result = select(repo, changed, extra_full=extra)
    except RuntimeError as exc:
        print(f"test-select: {exc}", file=sys.stderr)
        return 2
    if args.json_file:
        Path(args.json_file).write_text(json.dumps(result))
    print(json.dumps(result, indent=1) if args.json else render(result, summary=args.summary))
    return 3 if result["verdict"] == "full-required" else 0


if __name__ == "__main__":
    sys.exit(main())
