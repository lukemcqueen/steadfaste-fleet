#!/usr/bin/env python3
"""Live docs must not point at files that do not exist.

Extends tests/test_readme_references.py (README only) to every CURRENT doc:
README.md, CONTRIBUTING.md, AGENTS.md and docs/**/*.md except the archive and the
proposal/record areas. Two checks:

  1. every relative markdown link `[x](path)` resolves to a file;
  2. every backticked repo path (`ops/...`, `core/...`, `tests/...` ...) exists, in the
     non-proposal docs. Design/plan/review/PRD/ADR/template docs legitimately name files
     they propose to create, so only (1) applies there.

A reference that is deliberately dangling (a private-repo pointer, a retired name quoted
as history) goes in docs/docs-reference-exemptions.txt as `<doc>|<reference>` with a
reason after `#`. Archived docs (docs/older/) and run evidence (docs/evidence/) are skipped.
"""
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EXEMPT_FILE = REPO / "docs" / "docs-reference-exemptions.txt"
SKIP_PREFIX = ("docs/older/", "docs/evidence/")
PROPOSAL_PREFIX = ("docs/design/", "docs/plans/", "docs/reviews/", "docs/prd/",
                   "docs/adr/", "docs/templates/", "docs/external/")
PATH_RE = re.compile(r"`((?:ops|core|mcp-servers|tools|docs|tests|skills|plugins|evals)/[\w./-]+\.\w+)`")
LINK_RE = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


def live_docs():
    out = subprocess.check_output(["git", "ls-files", "*.md"], cwd=REPO, text=True).split()
    top = {"README.md", "CONTRIBUTING.md", "AGENTS.md"}
    return [d for d in out if (d in top or d.startswith("docs/")) and not d.startswith(SKIP_PREFIX)]


def exemptions():
    ex = set()
    if EXEMPT_FILE.exists():
        for line in EXEMPT_FILE.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "|" in line:
                d, r = line.split("|", 1)
                ex.add((d.strip(), r.strip()))
    return ex


def dangling(doc, text, ex):
    found = []
    base = (REPO / doc).parent
    for link in LINK_RE.findall(text):
        if re.match(r"(https?:|mailto:|tel:)", link) or (doc, link) in ex:
            continue
        if not (base / link).resolve().exists():
            found.append(link)
    if not doc.startswith(PROPOSAL_PREFIX):
        for p in PATH_RE.findall(text):
            if "*" in p or (doc, p) in ex:
                continue
            if not (REPO / p).exists():
                found.append(p)
    return found


def test_live_docs_have_no_dangling_references():
    ex = exemptions()
    bad = {}
    for doc in live_docs():
        d = dangling(doc, (REPO / doc).read_text(errors="ignore"), ex)
        if d:
            bad[doc] = sorted(set(d))
    assert not bad, "dangling references in live docs (fix, archive, or exempt with a reason):\n" + \
        "\n".join(f"  {k}: {v}" for k, v in bad.items())


def test_check_can_fail():
    """Negative control: a doc naming a missing file and a missing link must be caught."""
    text = "see `ops/scripts/definitely-not-here.py` and [x](./nope.md)"
    assert dangling("docs/architecture.md", text, set()) == ["./nope.md", "ops/scripts/definitely-not-here.py"]
    assert dangling("docs/architecture.md", text, {("docs/architecture.md", "./nope.md"),
            ("docs/architecture.md", "ops/scripts/definitely-not-here.py")}) == []
    assert dangling("docs/design/x.md", "`ops/scripts/definitely-not-here.py`", set()) == []
