#!/usr/bin/env python3
"""The deploy register() map cannot silently forget a file, and new paths follow one rule.

`fleet-update.sh` deploys an explicit list. That has three weak spots, and each one shipped
defects before these checks existed:

  * a file that is used but never registered passes every repo test (the repo always has the
    file) and is missing on the host: the package age checker was never deployed, so the safe
    installer refused every install;
  * a renamed deployed file leaves old names behind in the code that runs it: the bus setup
    looked for `bus-watch.sh` long after it shipped as `orch-bus-watch.sh`;
  * the deployed path of a file could be anything, so nobody could predict it.

`ops/deploy-registry-exceptions.txt` holds every accepted exception, one per line, with a
reason (`path` lines need none: they are the older paths). A line that no longer matches
anything fails. Adding a line is possible on purpose, and shows up in review.

Each check has a known-bad control: a tiny fake repo with exactly that defect.

Run: python3 -m pytest tests/test_deploy_registry_rules.py -q
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
UPDATE_SH = "ops/scripts/fleet-update.sh"
EXCEPTIONS = "ops/deploy-registry-exceptions.txt"
HOME_PREFIX = "${FLEET_DEPLOY_HOME}/"

# Where runtime code lives. Installers (ops/install, ops/deploy) run from the checkout.
SCOPE = ("ops/scripts/", "ops/offline/", "ops/services/", "ops/web-cache/", "mcp-servers/", "core/")
CODE = (".py", ".sh", ".sql")
# Directories the shipped code puts on sys.path, in the repo layout.
IMPORT_ROOTS = ("ops/scripts", "ops/scripts/manage", "core", "ops/scripts/health",
                "mcp-servers", "ops/scripts/agent", "ops/offline", "ops/services/mycortex-mem")

_ROW = re.compile(r'^\s*(register|register_orch)\s+"([^"]+)"\s+"([^"]+)"', re.M)
_ANY_CALL = re.compile(r'^[ \t]*(?:register|register_orch)[ \t]+\S.*$', re.M)
# ~/.steadfaste-fleet/<file>, however the home is spelled, f-string braces included.
_REFERENCE = re.compile(
    r'(?:(?<![\w-])\.steadfaste-fleet|\$\{{0,2}(?:FLEET_DEPLOY_HOME|FLEET_HOME|DEPLOY_HOME)\}{0,2})'
    r'/([\w-]+(?:/[\w.-]+)*\.(?:py|sh|sql))\b')
_PATH_JOIN = re.compile(r'["\']\s*/\s*f?["\']')
_REFERRING = (".py", ".sh", ".service", ".timer", ".yml", ".yaml", ".json", ".toml", ".plist", ".template")
_NOT_SHIPPED = ("tests/", "docs/", "skills/", "ops/evidence/")


class Registry:
    """The map, the tracked files and the accepted exceptions of one checkout."""

    def __init__(self, root: Path, tracked: list[str]):
        self.root = root
        self.tracked = set(tracked)
        self.text = (root / UPDATE_SH).read_text()
        self.rows = [(kind, src, dest) for kind, src, dest in _ROW.findall(self.text)]
        self.sources = {src for _, src, _ in self.rows}
        self.home_rows = [(src, dest[len(HOME_PREFIX):]) for _, src, dest in self.rows
                          if dest.startswith(HOME_PREFIX)]
        self.dests = {dest for _, dest in self.home_rows}
        # What every host has: `register_orch` files reach the orchestrators only.
        self.everywhere = {src for kind, src, _ in self.rows if kind == "register"}
        self.dests_everywhere = {dest[len(HOME_PREFIX):] for kind, _, dest in self.rows
                                 if kind == "register" and dest.startswith(HOME_PREFIX)}
        self.lines = [ln for ln in (root / EXCEPTIONS).read_text().splitlines()
                      if ln.strip() and not ln.startswith("#")]
        self.paths: set[tuple[str, str]] = set()
        self.repo_only: dict[str, str] = {}
        self.references: dict[str, str] = {}
        self.imports: dict[str, str] = {}
        self.malformed: list[str] = []
        for line in self.lines:
            kind, _, rest = line.partition(" ")
            value, _, reason = (part.strip() for part in rest.partition("#"))
            src, arrow, dest = (part.strip() for part in value.partition("->"))
            if kind == "path" and arrow and src and dest:
                self.paths.add((src, dest))
            elif kind == "repo-only" and value and reason:
                self.repo_only[value] = reason
            elif kind == "import" and arrow and src and dest and reason:
                self.imports[f"{src} -> {dest}"] = reason
            elif kind == "reference" and value and reason:
                self.references[value] = reason
            else:
                self.malformed.append(line)


@pytest.fixture(scope="module")
def registry() -> Registry:
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True)
    return Registry(REPO, out.stdout.splitlines())


def rule_path(src: str) -> str:
    return src[len("ops/"):] if src.startswith("ops/") else src


# ── the findings, one function per rule ─────────────────────────────

def unreadable_rows(reg: Registry) -> list[str]:
    """register calls the parser cannot read would drop out of every other check."""
    return [ln.strip() for ln in _ANY_CALL.findall(reg.text) if not _ROW.match(ln)]


def missing_sources(reg: Registry) -> list[str]:
    return sorted(s for s in reg.sources if s not in reg.tracked)


def duplicate_destinations(reg: Registry) -> list[str]:
    seen: set[str] = set()
    return sorted({d for _, _, d in reg.rows if d in seen or seen.add(d)})


def off_rule_paths(reg: Registry) -> set[tuple[str, str]]:
    """Rows that break the rule: strip the leading `ops/`, or sit beside the package's
    own `__init__.py` when that package is registered."""
    by_source: dict[str, set[str]] = {}
    for src, dest in reg.home_rows:
        by_source.setdefault(src, set()).add(dest)
    off = set()
    for src, dest in reg.home_rows:
        if dest == rule_path(src):
            continue
        init = f"{Path(src).parent}/__init__.py"
        package_dirs = {Path(d).parent for d in by_source.get(init, ())}
        if src != init and Path(dest).name == Path(src).name and Path(dest).parent in package_dirs:
            continue
        off.add((src, dest))
    return off


def _covers(entry: str, path: str) -> bool:
    return path.startswith(entry) if entry.endswith("/") else path == entry


def unlisted_files(reg: Registry) -> list[str]:
    return sorted(f for f in reg.tracked
                  if f.startswith(SCOPE) and f.endswith(CODE) and f not in reg.sources
                  and "/tests/" not in f and not any(_covers(e, f) for e in reg.repo_only))


def _imports(path: Path, rel: str) -> set[str]:
    """Repo-relative module stems (no suffix) that a file may import."""
    here = Path(rel).parent
    stems: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = here
            for _ in range(node.level - 1):
                base = base.parent
            if node.module:
                base = base / node.module.replace(".", "/")
            stems |= {str(base)} | {f"{base}/{a.name}" for a in node.names}
            continue
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        else:
            continue
        for name in names:
            if name.split(".")[0] not in sys.stdlib_module_names:
                stems.add("?" + name.replace(".", "/"))
    return stems


def unregistered_imports(reg: Registry) -> list[str]:
    """`importer -> module` for each repo module a deployed file imports that its hosts lack.

    A `repo-only` line does not excuse the import: such a file is by definition absent."""
    found = set()
    for src in reg.sources & reg.tracked:
        available = reg.everywhere if src in reg.everywhere else reg.sources
        if not src.endswith(".py"):
            continue
        for stem in _imports(reg.root / src, src):
            roots = dict.fromkeys((str(Path(src).parent), *IMPORT_ROOTS))
            stems = [f"{r}/{stem[1:]}" for r in roots] if stem.startswith("?") else [stem]
            hits = [f for s in stems for f in (f"{s}.py", f"{s}/__init__.py") if f in reg.tracked]
            # Any registered candidate satisfies it: a module may ship under another root.
            if hits and not any(h in available for h in hits):
                found.add(f"{src} -> {hits[0]}")
    return sorted(found)


def dangling_references(reg: Registry) -> dict[str, set[str]]:
    """Deployed paths that shipped code names but the map never creates on its hosts."""
    found: dict[str, set[str]] = {}
    for rel in reg.tracked:
        if not rel.endswith(_REFERRING) or rel.startswith(_NOT_SHIPPED):
            continue
        path = reg.root / rel
        if path.is_symlink() or not path.is_file():
            continue
        # The deploy script holds the whole map, orchestrator-only rows included.
        known = (reg.dests_everywhere if rel in reg.everywhere and rel != UPDATE_SH else reg.dests)
        for dest in _REFERENCE.findall(_PATH_JOIN.sub("/", path.read_text(errors="ignore"))):
            if dest not in known:
                found.setdefault(dest, set()).add(rel)
    return found


def out_of_order(lines: list[str]) -> list[str]:
    return [b for a, b in zip(lines, lines[1:]) if a >= b]


_COUNT = re.compile(r'\b\d{2,}\*{0,2} [^.\n]{0,40}\b(?:regist\w+|follow|entries|lines|derivable)\b'
                    r'|\bof (?:the )?(?:same )?[~*]{0,2}\d{2,}\b')


def hand_written_count(line: str) -> bool:
    return bool(_COUNT.search(line))


def stale_lines(reg: Registry) -> list[str]:
    """Exceptions that excuse nothing any more."""
    off, dangling = off_rule_paths(reg), dangling_references(reg)
    stale = [f"path {s} -> {d}" for s, d in reg.paths - off]
    for entry in reg.repo_only:
        covered = [f for f in reg.tracked if _covers(entry, f) and f.endswith(CODE)]
        if not covered or any(f in reg.sources for f in covered):
            stale.append(f"repo-only {entry}")
    imports = set(unregistered_imports(reg))
    stale += [f"import {i}" for i in reg.imports if i not in imports]
    stale += [f"reference {d}" for d in reg.references if d not in dangling]
    return sorted(stale)


# ── this checkout ───────────────────────────────────────────────────

def test_every_register_call_is_readable(registry):
    assert registry.rows, "no register() rows parsed: fix the parser, not the assertion"
    assert not unreadable_rows(registry), (
        'write each call on one line as: register "<repo path>" "<deployed path>"\n  '
        + "\n  ".join(unreadable_rows(registry)))


def test_every_registered_source_is_in_git(registry):
    """The deploy reads the working tree, so a source that .gitignore hides (it carries broad
    patterns such as `*token*`) deploys where it was written and nowhere else. That happened
    to the live-token guard: its unit pointed at a file no other host had."""
    assert not missing_sources(registry), (
        "registered but not tracked by git. Either the file was renamed or removed (fix its "
        "register line) or .gitignore hides it, and then no other host receives it:\n  "
        + "\n  ".join(missing_sources(registry)))


def test_no_two_files_deploy_to_one_path(registry):
    assert not duplicate_destinations(registry), duplicate_destinations(registry)


def test_every_runtime_file_is_registered_or_listed_repo_only(registry):
    assert not unlisted_files(registry), (
        f"these files never reach a host. Add a register line in {UPDATE_SH}, or, if the file "
        f"runs from the checkout only, a `repo-only <path>  # reason` line in {EXCEPTIONS}:\n  "
        + "\n  ".join(unlisted_files(registry)))


def test_everything_shipped_code_imports_is_shipped(registry):
    bad = [i for i in unregistered_imports(registry) if i not in registry.imports]
    assert not bad, (
        "imported by a deployed file but not deployed to the same hosts, so the import fails "
        "there (register_orch files reach the orchestrators only):\n  " + "\n  ".join(bad))


def test_every_deployed_path_named_in_code_exists_in_the_map(registry):
    bad = {d: s for d, s in dangling_references(registry).items() if d not in registry.references}
    assert not bad, "no register line creates these paths:\n  " + "\n  ".join(
        f"{d} <- {', '.join(sorted(s))}" for d, s in sorted(bad.items()))


def test_new_deployed_paths_follow_the_rule(registry):
    new = off_rule_paths(registry) - registry.paths
    assert not new, (
        "a new file deploys to its repo path without the leading `ops/`, or beside its "
        "package's __init__.py. Change these destinations:\n  "
        + "\n  ".join(f"{s} -> {d}   (rule: {rule_path(s)})" for s, d in sorted(new)))


def test_exceptions_file_is_well_formed_sorted_and_not_stale(registry):
    assert not registry.malformed, f"unreadable lines (a reason is required): {registry.malformed}"
    assert not out_of_order(registry.lines), f"keep the lines sorted and unique: {out_of_order(registry.lines)}"
    assert not stale_lines(registry), (
        f"remove these lines from {EXCEPTIONS}, they excuse nothing:\n  "
        + "\n  ".join(stale_lines(registry)))


def test_registry_docs_carry_no_hand_written_counts():
    """A count in prose is wrong after the next register line and conflicts in every merge."""
    bad = []
    for rel in ("docs/deploy-registry-pattern.md", "ops/scripts/fleet_lib/paths.py",
                "ops/scripts/manage/deployed-path.py", "tests/test_repo_resource_paths.py"):
        for n, line in enumerate((REPO / rel).read_text().splitlines(), 1):
            if hand_written_count(line):
                bad.append(f"{rel}:{n}: {line.strip()}")
    assert not bad, "describe the rule, not the number:\n  " + "\n  ".join(bad)


# ── known-bad controls: each check fails on its own defect ──────────

GOOD = {
    "ops/scripts/a.py": "import helper\n",
    "ops/scripts/helper.py": "",
    "ops/scripts/pkg/__init__.py": "",
    "ops/scripts/pkg/mod.py": "",
    "ops/scripts/tool.sh": "python3 ~/.steadfaste-fleet/scripts/a.py\n",
}
GOOD_ROWS = [
    ("ops/scripts/a.py", "scripts/a.py"),
    ("ops/scripts/helper.py", "scripts/helper.py"),
    ("ops/scripts/pkg/__init__.py", "scripts/moved/__init__.py"),
    ("ops/scripts/pkg/mod.py", "scripts/moved/mod.py"),
    ("ops/scripts/tool.sh", "scripts/tool.sh"),
]
GOOD_LINES = ["path ops/scripts/pkg/__init__.py -> scripts/moved/__init__.py",
              f"repo-only {UPDATE_SH}  # the deploy itself"]


def _fake(tmp: Path, files=None, rows=None, lines=None, extra="") -> Registry:
    files = {**GOOD, **(files or {})}
    body = "".join(f'register "{s}" "{HOME_PREFIX}{d}"\n' for s, d in (rows or GOOD_ROWS))
    files[UPDATE_SH] = "register() {\n  :\n}\n" + body + extra
    files[EXCEPTIONS] = "\n".join(GOOD_LINES if lines is None else lines) + "\n"
    for rel, text in files.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(text)
    return Registry(tmp, list(files))


def test_control_a_correct_repo_has_no_findings(tmp_path):
    reg = _fake(tmp_path)
    assert len(reg.rows) == len(GOOD_ROWS)
    for check in (unreadable_rows, missing_sources, duplicate_destinations, unlisted_files,
                  unregistered_imports, dangling_references, stale_lines):
        assert not check(reg), check.__name__
    assert off_rule_paths(reg) == reg.paths


def test_control_unreadable_row(tmp_path):
    assert unreadable_rows(_fake(tmp_path, extra="  register $src $dest\n")) == ["register $src $dest"]


def test_control_renamed_source(tmp_path):
    assert missing_sources(_fake(tmp_path, rows=[*GOOD_ROWS, ("ops/scripts/old.py", "scripts/old.py")])) \
        == ["ops/scripts/old.py"]


def test_control_two_files_one_destination(tmp_path):
    reg = _fake(tmp_path, rows=[*GOOD_ROWS, ("ops/scripts/helper.py", "scripts/a.py")])
    assert duplicate_destinations(reg) == [HOME_PREFIX + "scripts/a.py"]


def test_control_forgotten_file(tmp_path):
    reg = _fake(tmp_path, files={"ops/scripts/new.sh": ""})
    assert unlisted_files(reg) == ["ops/scripts/new.sh"]


@pytest.mark.parametrize("statement", ["import late", "from late import x"])
def test_control_forgotten_import(tmp_path, statement):
    reg = _fake(tmp_path, files={"ops/scripts/a.py": statement, "ops/scripts/late.py": ""})
    assert unregistered_imports(reg) == ["ops/scripts/a.py -> ops/scripts/late.py"]


def test_control_a_repo_only_line_does_not_excuse_the_import(tmp_path):
    reg = _fake(tmp_path, files={"ops/scripts/a.py": "import late", "ops/scripts/late.py": ""},
                lines=[*GOOD_LINES, "repo-only ops/scripts/late.py  # silenced"])
    assert not unlisted_files(reg)
    assert unregistered_imports(reg) == ["ops/scripts/a.py -> ops/scripts/late.py"]


@pytest.mark.parametrize("user_kind, found", [("register", True), ("register_orch", False)])
def test_control_orchestrator_only_file_used_on_every_host(tmp_path, user_kind, found):
    files = {"ops/scripts/user.py": "import orch\n# ~/.steadfaste-fleet/scripts/orch.py\n",
             "ops/scripts/orch.py": ""}
    extra = (f'{user_kind} "ops/scripts/user.py" "{HOME_PREFIX}scripts/user.py"\n'
             f'register_orch "ops/scripts/orch.py" "{HOME_PREFIX}scripts/orch.py"\n')
    reg = _fake(tmp_path, files=files, extra=extra)
    assert bool(unregistered_imports(reg)) is found
    assert bool(dangling_references(reg)) is found


@pytest.mark.parametrize("line", [
    "**293 follow no rule at all**", "Only 175 of the 468", "480 register lines today",
    "of 289 register() calls", "192 of the ~289", "the map has 470 entries"])
def test_control_hand_written_count(line):
    assert hand_written_count(line)


def test_control_unsorted_or_repeated_lines():
    assert out_of_order(["b", "a"]) == ["a"] and out_of_order(["a", "a"]) == ["a"]
    assert not out_of_order(["a", "b"])


def test_control_forgotten_relative_import(tmp_path):
    reg = _fake(tmp_path, files={"ops/scripts/pkg/mod.py": "from . import late",
                                 "ops/scripts/pkg/late.py": ""})
    assert unregistered_imports(reg) == ["ops/scripts/pkg/mod.py -> ops/scripts/pkg/late.py"]


@pytest.mark.parametrize("text", [
    'bash "$HOME/.steadfaste-fleet/scripts/gone.sh"',
    'bash "${FLEET_DEPLOY_HOME}/scripts/gone.sh"',
    'x = f"""exec "${{HOME}}/.steadfaste-fleet/scripts/gone.sh" """',
    'P = Path.home() / ".steadfaste-fleet" / "scripts" / "gone.sh"',
])
def test_control_old_name_still_used(tmp_path, text):
    assert dangling_references(_fake(tmp_path, files={"ops/scripts/tool.sh": text})) \
        == {"scripts/gone.sh": {"ops/scripts/tool.sh"}}


def test_control_unpredictable_path(tmp_path):
    rows = [r for r in GOOD_ROWS if r[0] != "ops/scripts/a.py"] + [("ops/scripts/a.py", "tools/a.py")]
    reg = _fake(tmp_path, rows=rows)
    assert off_rule_paths(reg) - reg.paths == {("ops/scripts/a.py", "tools/a.py")}


@pytest.mark.parametrize("line", [
    "path ops/scripts/a.py -> elsewhere/a.py",
    "repo-only ops/scripts/a.py  # registered after all",
    "repo-only ops/scripts/gone/  # directory was removed",
    "reference scripts/a.py  # exists now",
    "import ops/scripts/a.py -> ops/scripts/gone.py  # import was removed",
])
def test_control_stale_exception(tmp_path, line):
    assert stale_lines(_fake(tmp_path, lines=[*GOOD_LINES, line])) == [line.partition("  #")[0]]


def test_control_exception_without_a_reason(tmp_path):
    line = "repo-only ops/scripts/a.py"
    assert _fake(tmp_path, lines=[*GOOD_LINES, line]).malformed == [line]
