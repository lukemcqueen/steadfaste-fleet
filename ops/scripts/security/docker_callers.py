#!/usr/bin/env python3
"""Inventory and ratchet for code that shells to Docker.

Every caller of `docker exec` / `sg docker` (the in-container DB pattern) or a
container lifecycle command (`docker restart|compose|ps|...`) needs the Docker
socket, which is root-equivalent on a rootful daemon. This tool makes the
inventory reproducible and stops it from growing.

  docker_callers.py            print the inventory, grouped by category
  docker_callers.py --json     the same as JSON
  docker_callers.py --check    ratchet: exit 1 if a file NOT in the allowlist
                               shells to docker (new caller), or if a file IN
                               the allowlist no longer does (stale entry: remove
                               it, so the list only shrinks). Exit 0 otherwise.
  docker_callers.py --write-allowlist   regenerate the allowlist from the tree
                               (operator use; the diff is what review checks)

Exit 2 (any mode) if the inventory cannot be measured completely: an
unreadable tracked file, or an unparseable cron manifest. Nothing partial is
ever reported as valid.

Scope: files tracked by git, excluding docs/, tests/ and *.md, and this tool
and its allowlist (which name the patterns). The cron manifest is reported
separately: the number of jobs whose prompt runs the `mycortex` CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
ALLOWLIST = HERE / "docker-callers.allow"
CRON_MANIFEST = "ops/install/cron-manifest.yaml"
SELF = {"ops/scripts/security/docker_callers.py",
        "ops/scripts/security/docker-callers.allow"}

_Q = r"""["']"""
EXEC_RE = re.compile(
    rf"docker{_Q}\s*,\s*{_Q}exec{_Q}"          # ["docker", "exec", ...]
    rf"|\bdocker\s+exec\b"                      # docker exec ...
    rf"|{_Q}sg{_Q}\s*,\s*{_Q}docker{_Q}"        # ["sg", "docker", ...]
    rf"|\bsg\s+docker\b")                       # sg docker -c ...
_LIFE = r"(?:compose|restart|start|stop|ps|inspect|logs|run|kill|rm|cp|pull)"
LIFECYCLE_RE = re.compile(
    rf"\bdocker\s+{_LIFE}\b"
    rf"|{_Q}docker{_Q}\s*,\s*{_Q}{_LIFE}{_Q}"
    rf"|\bdocker-compose\s")

# The scan matches these patterns on RAW BYTES (no decoding), so an
# undecodable byte anywhere in a file can never hide or alter a match.
EXEC_RE_B = re.compile(EXEC_RE.pattern.encode())
LIFECYCLE_RE_B = re.compile(LIFECYCLE_RE.pattern.encode())

# Category by path (first match wins). See docs/plans/container-socket-isolation.md.
CATEGORIES = [
    ("agent-runtime", re.compile(r"^plugins/|^ops/services/mycortex-mem/store\.py$")),
    ("agent-cli", re.compile(
        r"^ops/scripts/manage/(mycortex|task-db\.py|learning-ledger\.py|run-evals\.py"
        r"|bus-grant-sweep\.py|migrate-bus-todos\.py|fleet-agent-manager\.py)$"
        r"|^ops/scripts/fleet/fleet\.py$")),
    ("install-migrate-oneoff", re.compile(
        r"^ops/services/[^/]+/migrate\.py$|^ops/scripts/install/|^ops/install/"
        r"|^ops/evidence/|^ops/offline/|^ops/deploy/|^skills/|^tools/"
        r"|^ops/scripts/project-run-scripts/|^ops/scripts/manage/migrate-victoria-data\.sh$"
        r"|^ops/scripts/setup-fleet-langfuse\.sh$")),
    ("orchestrator-container-control", re.compile(r"^ops/")),
]


def category(path: str) -> str:
    for name, rx in CATEGORIES:
        if rx.search(path):
            return name
    return "unclassified"


def _tracked(repo: Path) -> list:
    """[(path, mode)] for every tracked entry (`git ls-files -s`). Mode 160000
    is a submodule (a commit pointer, not a file)."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "ls-files", "-s", "-z"],
                             capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise InventoryError(f"git ls-files failed: {e.__class__.__name__}: {e}") from e
    entries = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, sep, raw_path = rec.partition(b"\t")
        fields = meta.split()
        if not sep or not raw_path or not fields:
            raise InventoryError(f"unparseable git ls-files record: {rec[:80]!r}")
        # Paths are raw bytes; os.fsdecode round-trips ANY byte sequence
        # (surrogateescape), so a non-UTF-8 filename is scanned, never fatal.
        entries.append((os.fsdecode(raw_path), fields[0].decode("ascii", "replace")))
    return entries


def in_scope(path: str) -> bool:
    return not (path.startswith(("docs/", "tests/")) or path.endswith(".md")
                or path in SELF)


class InventoryError(RuntimeError):
    """The inventory could not be measured completely; never report it as valid."""


def scan(repo: Path = REPO) -> dict:
    """{path: {"kinds": [...], "category": str}} for every in-scope caller.

    A tracked file that cannot be read raises InventoryError: skipping it could
    hide a caller. So does a tracked regular file that is MISSING from the
    worktree (deleted, not yet checked out): it cannot be inventoried. Only a
    submodule (git mode 160000, a commit pointer) is skipped deliberately.

    A tracked SYMLINK (mode 120000) is skipped only when it resolves to another
    tracked in-scope regular file inside the repo, which is scanned under its
    own path; a link to an OUT-of-scope tracked file is scanned under the
    link's path (its content would otherwise never be inventoried).
    A dangling symlink, or one pointing outside the repo or at an untracked
    file, raises: its content cannot be inventoried."""
    found = {}
    entries = _tracked(repo)
    regular = {p for p, m in entries if m not in ("120000", "160000")}
    root = repo.resolve()
    for path, mode in entries:
        if not in_scope(path) or mode == "160000":
            continue
        f = repo / path
        if mode == "120000":
            target = f.resolve()
            try:
                rel = target.relative_to(root).as_posix()
            except ValueError:
                rel = None
            if not (rel in regular and target.is_file()):
                raise InventoryError(f"tracked symlink cannot be inventoried "
                                     f"(dangling, outside the repo, or untracked target): {path}")
            if in_scope(rel):
                continue   # the target is scanned under its own path
            # The target is out of scope (docs/, tests/, *.md), so it is never
            # scanned itself: scan its content here, under the link's path.
        elif not f.is_file():
            raise InventoryError(f"tracked file missing from the worktree: {path}")
        try:
            data = f.read_bytes()
        except OSError as e:
            raise InventoryError(f"cannot read tracked file {path}: {e}") from e
        kinds = [k for k, rx in (("exec", EXEC_RE_B), ("lifecycle", LIFECYCLE_RE_B))
                 if rx.search(data)]
        if kinds:
            found[path] = {"kinds": kinds, "category": category(path)}
    return found


MYCORTEX_CLI = "ops/scripts/manage/mycortex"


def mycortex_subcommands(repo: Path = REPO) -> list:
    """The CLI's real top-level subcommands, read from its argparse source, so
    prose like "the mycortex brain" never counts as an invocation."""
    try:
        src = (repo / MYCORTEX_CLI).read_text()
    except OSError as e:
        raise InventoryError(f"cannot read {MYCORTEX_CLI}: {e}") from e
    subs = sorted(set(re.findall(r'\bsub\.add_parser\(\s*"([\w-]+)"', src)))
    if not subs:
        raise InventoryError(f"no subcommands found in {MYCORTEX_CLI}")
    return subs


def _mycortex_cli_re(subs: list):
    return re.compile(r"(?<![\w./-])mycortex\s+(?:" + "|".join(map(re.escape, subs)) + r")\b")


def cron_mycortex_jobs(repo: Path = REPO) -> list:
    """Names of cron-manifest jobs whose prompt runs the `mycortex` CLI.

    Raises InventoryError if the manifest is missing, unparseable, or has no
    job list: an empty result must only ever mean "no such jobs"."""
    try:
        import yaml
        data = yaml.safe_load((repo / CRON_MANIFEST).read_text())
    except Exception as e:
        raise InventoryError(f"cannot parse {CRON_MANIFEST}: "
                             f"{e.__class__.__name__}: {e}") from e
    # Schema: a mapping with a `crons` list of job mappings, each with a
    # string `name` (the manifest's real shape). Anything else fails closed.
    jobs = data.get("crons") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise InventoryError(f"{CRON_MANIFEST}: expected a top-level `crons` list")
    # `prompt` is optional (script-only jobs have none) but, when present,
    # must be a string: a non-string prompt is malformed, never a "non-match".
    bad = [i for i, j in enumerate(jobs)
           if not (isinstance(j, dict) and isinstance(j.get("name"), str)
                   and ("prompt" not in j or isinstance(j["prompt"], str)))]
    if bad:
        raise InventoryError(f"{CRON_MANIFEST}: malformed crons entries "
                             f"(need a string name; prompt, if present, a string): {bad[:5]}")
    rx = _mycortex_cli_re(mycortex_subcommands(repo))
    return [j.get("name") for j in jobs
            if rx.search(j.get("prompt", ""))]


def _show(path: str) -> str:
    """Printable form of a path that may hold surrogate-escaped bytes."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def read_allowlist(path: Path = ALLOWLIST) -> set:
    """Entries are raw path bytes, one per line (os.fsdecode round-trips any
    filename, including non-UTF-8)."""
    if not path.exists():
        return set()
    return {os.fsdecode(ln.strip()) for ln in path.read_bytes().splitlines()
            if ln.strip() and not ln.lstrip().startswith(b"#")}


def write_allowlist(found, path: Path = ALLOWLIST) -> None:
    header = (b"# Files allowed to shell to docker. This list may only SHRINK.\n"
              b"# Generated by docker_callers.py --write-allowlist; see\n"
              b"# docs/plans/container-socket-isolation.md.\n")
    path.write_bytes(header + b"".join(os.fsencode(p) + b"\n" for p in sorted(found)))


def check(found: dict, allowed: set) -> tuple:
    """(new, stale): callers missing from the allowlist, and allowlisted files
    that no longer call docker (or no longer exist)."""
    new = sorted(set(found) - allowed)
    stale = sorted(allowed - set(found))
    return new, stale


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--write-allowlist", action="store_true")
    a = ap.parse_args(argv)
    try:
        found = scan()
        jobs = None if (a.check or a.write_allowlist) else cron_mycortex_jobs()
    except InventoryError as e:
        print(f"ERROR: inventory incomplete: {e}", file=sys.stderr)
        return 2
    if a.check:
        new, stale = check(found, read_allowlist())
        for p in new:
            print(f"NEW docker caller (not allowlisted): {_show(p)} "
                  f"[{','.join(found[p]['kinds'])}; {found[p]['category']}]")
        for p in stale:
            print(f"STALE allowlist entry (no longer calls docker): {_show(p)}")
        if new or stale:
            print("FAIL: agent code must not shell to docker; see "
                  "docs/plans/container-socket-isolation.md")
            return 1
        print(f"OK: {len(found)} allowlisted docker callers, none new")
        return 0
    if a.write_allowlist:
        write_allowlist(found)
        print(f"wrote {ALLOWLIST} ({len(found)} entries)")
        return 0
    if a.json:
        print(json.dumps({"callers": {_show(p): i for p, i in found.items()},
                          "cron_mycortex_cli_jobs": jobs}, indent=2))
        return 0
    by_cat: dict = {}
    for p, info in sorted(found.items()):
        by_cat.setdefault(info["category"], []).append((p, info["kinds"]))
    exec_n = sum(1 for i in found.values() if "exec" in i["kinds"])
    print(f"{len(found)} files shell to docker ({exec_n} with exec/sg docker)")
    for cat in [c for c, _ in CATEGORIES] + ["unclassified"]:
        if cat in by_cat:
            print(f"\n[{cat}] {len(by_cat[cat])}")
            for p, kinds in by_cat[cat]:
                print(f"  {_show(p)}  ({','.join(kinds)})")
    print(f"\ncron-manifest jobs whose prompt runs the mycortex CLI: {len(jobs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
