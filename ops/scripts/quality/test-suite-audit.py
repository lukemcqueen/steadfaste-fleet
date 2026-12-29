#!/usr/bin/env python3
"""test-suite-audit.py: where does the test suite waste time, and what in it is dead or duplicated?

A deterministic, read-only report for the periodic test review (operator 2026-12-29: "minimize tests, cleanup,
merge, de-duplicate ... fix these periodically"). No model, no network, runs nothing: it reads the test files and,
when there is one, the per-test durations a previous pytest run recorded.

WHAT IT REPORTS
  time         total recorded time, the slowest tests and files, how concentrated the time is, tests over the slow
               limit that carry no @pytest.mark.slow (pytest.ini asks for the mark)
  never-run    test_*.py files in which pytest collects nothing (script-style files: a full run imports them and
               runs none of their checks), and other scripts under the test directories that no code names
  duplicates   test functions with identical bodies, helper functions copied between test files, the helper names
               redefined most often
  cost         real sleeps, subprocess calls, tests with no assertion, per file
  merge        families of test files with one or two tests each

DURATIONS  --durations FILE: {nodeid: seconds} as tests/plugins/fleet_pytest_progress.py writes it
           (.pytest_durations.json, found by itself in --repo), or --junit FILE: a pytest --junitxml report.
           Without either the time section says so and everything else still runs.

USAGE
  test-suite-audit.py [--repo DIR] [--tests DIR ...] [--durations FILE | --junit FILE] [--top N] [--out FILE]
                      [--json FILE]
  test-suite-audit.py --check [--repo DIR]     exit 1 on a hard finding that ops/test-audit-allow.txt does not list

HARD FINDINGS (--check; the static ones are also a test, tests/test_test_suite_audit.py)
  zero-test     a test_*.py file with no collectable test: its checks never run in a pytest run. Also a file that
                does not parse, or that is switched off as a whole. Read from the source, so not seen: a file in a
                conftest's collect_ignore, or a skip decided at run time
  slow-unmarked a test recorded over SLOW_SECONDS without @pytest.mark.slow (only when durations are present)
The allow file lists `<class> <path or nodeid>  # reason`, one per line. It only shrinks: an entry whose finding
is gone is itself a finding (stale-allow), so a fixed file cannot quietly regress.

EXIT 0 report written / check clean, 1 check found something, 2 usage error.
"""
from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import json
import re
import subprocess
import sys
import warnings
import xml.etree.ElementTree as ET
from pathlib import Path

TEST_DIRS = ("tests", "core/governance/tests")
ALLOW_FILE = "ops/test-audit-allow.txt"
SLOW_SECONDS = 60.0        # pytest.ini: a test over ~60 s says so with @pytest.mark.slow
WORTH_A_LOOK_SECONDS = 5.0  # a single test above this is listed as a speed-up candidate
MIN_DUP_NODES = 25         # smaller bodies are too trivial to call duplicates
SKIP_PARTS = {"fixtures", "artifacts", "__pycache__", "plugins"}

ASSERTING_CALLS = re.compile(
    r"^(raises|warns|fail|skip|exit|assert\w*|_?(assert|check|expect|verify|must)\w*)$")


def _name(func: ast.AST) -> str:
    return getattr(func, "attr", getattr(func, "id", "")) or ""


def _body_hash(fn: ast.AST) -> str:
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]  # a different docstring does not make two tests different
    # The decorators count: the same body over other parametrize cases checks something else.
    dump = ast.dump(ast.Module(body=body + [ast.Expr(d) for d in fn.decorator_list], type_ignores=[]),
                    annotate_fields=False)
    return hashlib.sha1(dump.encode()).hexdigest()


def _asserts(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, (ast.Assert, ast.Raise)):
            return True
        if isinstance(node, ast.Call) and ASSERTING_CALLS.match(_name(node.func)):
            return True
    return False


def _slow_marked(fn: ast.AST) -> bool:
    return any("slow" in ast.dump(d) for d in getattr(fn, "decorator_list", []))


def test_files(repo: Path, dirs: tuple[str, ...] = TEST_DIRS) -> list[Path]:
    out = []
    for d in dirs:
        base = repo / d
        if base.is_dir():
            out += [p for p in base.rglob("test_*.py") if not SKIP_PARTS & set(p.relative_to(repo).parts)]
    return sorted(out)


def scan_file(path: Path, rel: str) -> dict:
    src = path.read_text(errors="ignore")
    info = {"path": rel, "lines": src.count("\n") + 1, "tests": [], "helpers": [], "no_assert": [],
            "slow_marked": [], "syntax_error": None, "inherits": False, "off": False,
            "sleeps": len(re.findall(r"\b(?:time|asyncio)\.sleep\(", src)),
            "subprocess": len(re.findall(r"\bsubprocess\.(?:run|Popen|check_output|check_call|call)\(", src))}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # the audited file's own escapes are not ours to report
            tree = ast.parse(src)
    except SyntaxError as exc:
        info["syntax_error"] = str(exc)
        return info
    module_slow = any(isinstance(n, ast.Assign) and any(_name(t) == "pytestmark" for t in n.targets)
                      and "slow" in ast.dump(n.value) for n in tree.body)

    # Switched off as a whole: `__test__ = False`, or an unconditional pytest.skip(..., allow_module_level=True).
    info["off"] = any(
        (isinstance(n, ast.Assign) and any(_name(t) == "__test__" for t in n.targets)
         and isinstance(n.value, ast.Constant) and not n.value.value)
        or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and _name(n.value.func) == "skip"
            and any(k.arg == "allow_module_level" for k in n.value.keywords))
        for n in tree.body)

    def visit(body, in_test_class):
        for node in body:
            if isinstance(node, ast.ClassDef):
                # pytest collects every unittest.TestCase subclass, and a Test* class unless it has a constructor
                case = any("TestCase" in ast.dump(b) for b in node.bases)
                built = any(isinstance(n, ast.FunctionDef) and n.name in ("__init__", "__new__") for n in node.body)
                collected = case or (node.name.startswith("Test") and not built)
                info["inherits"] |= collected and any(_name(b) not in ("object", "TestCase") for b in node.bases)
                visit(node.body, collected)
            elif isinstance(node, (ast.If, ast.Try, ast.With)) and in_test_class is None:
                for part in ("body", "orelse", "finalbody"):
                    visit(getattr(node, part, []), None)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body, None)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_test = node.name.startswith("test_") and (in_test_class is not False)
                if is_test:
                    size = sum(1 for _ in ast.walk(node))
                    info["tests"].append({"name": node.name, "hash": _body_hash(node), "size": size})
                    if not _asserts(node):
                        info["no_assert"].append(node.name)
                    if module_slow or _slow_marked(node):
                        info["slow_marked"].append(node.name)
                elif in_test_class is None and len(node.body) >= 4:
                    info["helpers"].append({"name": node.name, "hash": _body_hash(node)})

    # in_test_class: None at module level, True inside Test*, False inside any other class (not collected)
    visit(tree.body, None)
    return info


def load_durations(repo: Path, durations: str | None, junit: str | None) -> tuple[dict[str, float], str]:
    if junit:
        out: dict[str, float] = {}
        for case in ET.parse(junit).getroot().iter("testcase"):
            cls, name = case.get("classname", ""), case.get("name", "")
            parts = cls.split(".")
            # classname is dotted module path, plus the class for a method: find the module boundary on disk
            for cut in range(len(parts), 0, -1):
                mod = repo.joinpath(*parts[:cut]).with_suffix(".py")
                if mod.is_file():
                    nodeid = "::".join(["/".join(parts[:cut]) + ".py", *parts[cut:], name])
                    break
            else:
                nodeid = f"{cls}::{name}"
            out[nodeid] = out.get(nodeid, 0.0) + float(case.get("time") or 0.0)
        return out, f"junit report {junit}"
    path = Path(durations) if durations else repo / ".pytest_durations.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text())
        except ValueError as exc:
            raise SystemExit(f"test-suite-audit: {path} is not JSON: {exc}")
        return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}, f"durations history {path}"
    if durations:
        raise SystemExit(f"test-suite-audit: no such durations file: {path}")
    return {}, ""


def unreferenced_scripts(repo: Path, dirs: tuple[str, ...] = TEST_DIRS) -> list[str]:
    """Scripts under the test directories that pytest does not collect and no tracked code names."""
    out = []
    for d in dirs:
        base = repo / d
        if not base.is_dir():
            continue
        for p in sorted(base.iterdir()):
            if not p.is_file() or p.suffix not in (".py", ".sh"):
                continue
            if p.suffix == ".py" and (p.name.startswith("test_") or p.name in ("conftest.py", "__init__.py")):
                continue
            rel = str(p.relative_to(repo))
            try:
                hits = subprocess.run(
                    ["git", "-C", str(repo), "grep", "-l", "-F", p.name, "--", ".", f":!{rel}",
                     ":!docs", ":!*.md", ":!*.txt"],
                    capture_output=True, text=True, timeout=60).stdout.split()
            except (OSError, subprocess.SubprocessError):
                return []  # not a git checkout: nothing can be said
            if not hits:
                out.append(rel)
    return out


def load_allow(repo: Path) -> set[tuple[str, str]]:
    path = repo / ALLOW_FILE
    allow = set()
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                parts = line.split(None, 1)
                if len(parts) == 2:
                    allow.add((parts[0], parts[1].strip()))
    return allow


def audit(repo: Path, durations: dict[str, float], with_git: bool = True,
          dirs: tuple[str, ...] = TEST_DIRS) -> dict:
    files = [scan_file(p, str(p.relative_to(repo))) for p in test_files(repo, dirs)]
    by_body: dict[str, list[str]] = collections.defaultdict(list)
    by_helper: dict[str, list[str]] = collections.defaultdict(list)
    helper_names: collections.Counter = collections.Counter()
    slow_marked = set()
    for f in files:
        for t in f["tests"]:
            if t["size"] >= MIN_DUP_NODES:
                by_body[t["hash"]].append(f"{f['path']}::{t['name']}")
        for h in f["helpers"]:
            by_helper[h["hash"]].append(f"{f['path']}::{h['name']}")
        for name in {h["name"] for h in f["helpers"]}:
            helper_names[name] += 1
        slow_marked |= {(f["path"], n) for n in f["slow_marked"]}

    existing = {(f["path"], t["name"]) for f in files for t in f["tests"]}
    per_file: dict[str, float] = collections.defaultdict(float)
    for nodeid, secs in durations.items():
        per_file[nodeid.split("::", 1)[0]] += secs
    total = sum(durations.values())

    def unmarked(nodeid: str) -> bool:
        path, _, rest = nodeid.partition("::")
        func = rest.split("[", 1)[0].split("::")[-1]          # a parameter id may itself contain "::"
        # the history keeps tests that were since renamed or deleted: only a test that exists can lack the mark
        return (path, func) in existing and (path, func) not in slow_marked

    slow_unmarked = sorted(n for n, s in durations.items() if s > SLOW_SECONDS and unmarked(n))
    zero = sorted(f["path"] for f in files
                  if f["off"] or f["syntax_error"] or not (f["tests"] or f["inherits"]))
    ranked = sorted(per_file.items(), key=lambda kv: -kv[1])
    acc, files_for_half = 0.0, 0
    for _, secs in ranked:
        if acc >= total / 2:
            break
        acc += secs
        files_for_half += 1

    small = collections.defaultdict(list)
    for f in files:
        if 0 < len(f["tests"]) <= 2:
            stem = re.sub(r"^test_", "", Path(f["path"]).stem)
            small["_".join(stem.split("_")[:2])].append(f["path"])

    return {
        "inventory": {"files": len(files), "tests": sum(len(f["tests"]) for f in files),
                      "lines": sum(f["lines"] for f in files), "recorded_tests": len(durations),
                      "recorded_seconds": round(total, 1)},
        "slowest_tests": sorted(durations.items(), key=lambda kv: -kv[1]),
        "slowest_files": ranked,
        "files_for_half_the_time": files_for_half,
        "slow_unmarked": slow_unmarked,
        "zero_test_files": zero,
        "unreferenced_scripts": unreferenced_scripts(repo, dirs) if with_git else [],
        "syntax_errors": {f["path"]: f["syntax_error"] for f in files if f["syntax_error"]},
        "duplicate_tests": sorted((v for v in by_body.values() if len(v) > 1), key=lambda v: (-len(v), v)),
        "duplicate_helpers": sorted((v for v in by_helper.values() if len({x.split("::")[0] for x in v}) > 1),
                                    key=lambda v: (-len(v), v)),
        "helper_names": [kv for kv in helper_names.most_common(15) if kv[1] >= 5],
        "sleeps": sorted(((f["path"], f["sleeps"]) for f in files if f["sleeps"]), key=lambda kv: -kv[1]),
        "subprocess": sorted(((f["path"], f["subprocess"]) for f in files if f["subprocess"]), key=lambda kv: -kv[1]),
        "no_assert": {f["path"]: f["no_assert"] for f in files if f["no_assert"]},
        "merge_families": sorted(((k, v) for k, v in small.items() if len(v) >= 3), key=lambda kv: -len(kv[1])),
    }


def hard_findings(result: dict, allow: set[tuple[str, str]]) -> list[str]:
    found = {("zero-test", p) for p in result["zero_test_files"]} | \
            {("slow-unmarked", n) for n in result["slow_unmarked"]}
    out = [f"{cls} {what}" for cls, what in sorted(found - allow)]
    # a stale entry: the finding it excused is gone, so the entry must go too (the list only shrinks).
    # slow-unmarked entries can be judged only when durations were read.
    judged = {"zero-test"} | ({"slow-unmarked"} if result["inventory"]["recorded_tests"] else set())
    out += [f"stale-allow {cls} {what}" for cls, what in sorted(allow - found) if cls in judged]
    return out


def _fmt(secs: float) -> str:
    return f"{secs / 60:.1f} min" if secs >= 120 else f"{secs:.1f} s"


def render(result: dict, basis: str, top: int) -> str:
    inv = result["inventory"]
    L = ["# Test suite audit", "",
         f"{inv['files']} test files, {inv['tests']} test functions, {inv['lines']} lines.", ""]
    L += ["## Time", ""]
    if not inv["recorded_tests"]:
        L += ["No durations were found, so nothing can be said about time. Run the suite once "
              "(the heartbeat plugin writes `.pytest_durations.json`) or pass `--junit`.", ""]
    else:
        total = inv["recorded_seconds"]
        over = [(n, s) for n, s in result["slowest_tests"] if s >= WORTH_A_LOOK_SECONDS]
        L += [f"Source: {basis}. {inv['recorded_tests']} recorded test runs, {_fmt(total)} in total "
              "(parametrised cases count separately).",
              f"Half of the time is spent in {result['files_for_half_the_time']} files. "
              f"{len(over)} tests take {WORTH_A_LOOK_SECONDS:.0f} s or more: "
              f"{_fmt(sum(s for _, s in over))} together.", "",
              f"Slowest files (top {top}):", "", "| seconds | share | file |", "|---:|---:|---|"]
        L += [f"| {s:.1f} | {100 * s / total:.1f}% | `{p}` |" for p, s in result["slowest_files"][:top]]
        L += ["", f"Slowest tests (top {top}):", "", "| seconds | test |", "|---:|---|"]
        L += [f"| {s:.1f} | `{n}` |" for n, s in result["slowest_tests"][:top]]
        L += ["", f"Over {SLOW_SECONDS:.0f} s without `@pytest.mark.slow`: "
              + (", ".join(f"`{n}`" for n in result["slow_unmarked"]) or "none"), ""]

    def section(title, items, line, empty="none", limit=None):
        out = [f"## {title} ({len(items)})", ""]
        shown = items if limit is None else items[:limit]
        out += [line(i) for i in shown] or [empty]
        if limit is not None and len(items) > limit:
            out.append(f"- ... and {len(items) - limit} more (`--json` has all of them)")
        return out + [""]

    L += section("Never run: `test_*.py` files with no collectable test", result["zero_test_files"],
                 lambda p: f"- `{p}`")
    L += section("Never run: scripts in the test directories that no code names", result["unreferenced_scripts"],
                 lambda p: f"- `{p}`")
    L += section("Duplicate test bodies", result["duplicate_tests"], lambda v: "- " + ", ".join(f"`{x}`" for x in v),
                 limit=top)
    L += section("Helpers copied between test files", result["duplicate_helpers"],
                 lambda v: f"- {len(v)} copies: " + ", ".join(f"`{x}`" for x in v[:4]) + (" ..." if len(v) > 4 else ""),
                 limit=top)
    L += section("Helper names defined in five or more files", result["helper_names"],
                 lambda kv: f"- `{kv[0]}`: {kv[1]} files")
    L += section("Files that sleep", result["sleeps"], lambda kv: f"- `{kv[0]}`: {kv[1]} sleep calls", limit=top)
    L += section("Files that start the most processes", result["subprocess"],
                 lambda kv: f"- `{kv[0]}`: {kv[1]} subprocess calls", limit=top)
    L += section("Tests with no assertion", sorted(result["no_assert"].items()),
                 lambda kv: f"- `{kv[0]}`: " + ", ".join(kv[1]), limit=top)
    L += section("Families of one- and two-test files (merge candidates)", result["merge_families"],
                 lambda kv: f"- `{kv[0]}*`: {len(kv[1])} files: " + ", ".join(f"`{Path(p).name}`" for p in kv[1]),
                 limit=top)
    if result["syntax_errors"]:
        L += section("Files that do not parse", sorted(result["syntax_errors"].items()),
                     lambda kv: f"- `{kv[0]}`: {kv[1]}")
    return "\n".join(L).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--tests", action="append", metavar="DIR",
                    help=f"a test directory relative to --repo (repeatable; default: {', '.join(TEST_DIRS)})")
    ap.add_argument("--durations")
    ap.add_argument("--junit")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--out", help="write the markdown report here instead of stdout")
    ap.add_argument("--json", dest="json_out", help="also write every finding as JSON")
    ap.add_argument("--check", action="store_true", help="exit 1 on a hard finding the allow file does not list")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    dirs = tuple(args.tests) if args.tests else TEST_DIRS
    if not any((repo / d).is_dir() for d in dirs):
        print(f"test-suite-audit: no test directory ({', '.join(dirs)}) under {repo}", file=sys.stderr)
        return 2
    durations, basis = load_durations(repo, args.durations, args.junit)
    result = audit(repo, durations, with_git=not args.check, dirs=dirs)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, indent=1))
    if args.check:
        bad = hard_findings(result, load_allow(repo))
        for line in bad:
            print(line)
        print(f"test-suite-audit --check: {len(bad)} finding(s)" + ("" if bad else ", clean")
              + ("" if durations else " (no recorded durations: speed was not judged)"))
        return 1 if bad else 0
    text = render(result, basis, args.top)
    if args.out:
        Path(args.out).write_text(text)
        print(f"test-suite-audit: report written to {args.out}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
