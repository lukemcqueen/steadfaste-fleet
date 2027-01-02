"""Static guards (plan §8): seams are read only by fleet_seam and the delimited
inline blocks; the touched installers are bash-3.2 clean and parse under both bashes."""
from __future__ import annotations

import re
import subprocess

import pytest

from fleet_fixture import BASH32, REPO

SEAMS = ("FLEET_TEST_FAIL_AT", "FLEET_BASH4_CANDIDATES", "FLEET_TTY", "FLEET_SCAN_ROOTS",
         "FLEET_TEST_CLONE_URL")
# The ONLY places a seam variable may be read directly.
ALLOWED_BLOCKS = {
    "ops/scripts/fleet-update.sh": "fleet-inline:bash4-reexec",
    "ops/install/install.sh": "fleet-inline:pre-clone",
}
TOUCHED_SH = [
    "ops/scripts/install/paths.inc.sh", "ops/scripts/install/prereqs.inc.sh",
    "ops/scripts/install/repo-scan.inc.sh", "ops/scripts/install/mcp-surface.inc.sh",
    "ops/scripts/install/install-claude-mcp.sh", "ops/scripts/install/install-codex-mcp.sh",
    "ops/scripts/install/install-codex-governance.sh", "ops/scripts/install/install-opencode-governance.sh",
    "ops/scripts/install/install-opencode-mcp.sh", "ops/scripts/install/install-hermes-mcp.sh",
    "ops/scripts/install/install-claude-governance.sh", "ops/scripts/install/install-pi-mcp.sh",
    "ops/scripts/install/install-pi-integration.sh", "ops/scripts/install/install-score-hook.sh",
    "ops/scripts/install/install-fleet-update-cron.sh", "ops/scripts/install-crons.sh",
    # phase B
    "ops/install/install.sh", "ops/install/quick-start.sh",
    "ops/scripts/install/local-install.inc.sh", "ops/scripts/install/uninstall.sh",
]
BASH4_ONLY = [r"declare\s+-A", r"local\s+-A", r"\bmapfile\b", r"\breadarray\b",
              r"\$\{[A-Za-z_][A-Za-z0-9_]*,,\}", r"\$\{[A-Za-z_][A-Za-z0-9_]*\^\^\}", r"&>>",
              r"\|&"]


def _strip_block(path: str, text: str) -> str:
    tag = ALLOWED_BLOCKS.get(path)
    if not tag:
        return text
    return re.sub(rf"^# >>> {re.escape(tag)}\n.*?^# <<< {re.escape(tag)}$", "", text,
                  flags=re.S | re.M)


def _strip_fleet_seam(text: str) -> str:
    # The defaults table and fleet_seam itself are the sanctioned reader.
    text = re.sub(r"^_fleet_seam_default\(\) \{\n.*?^\}\n", "", text, flags=re.S | re.M)
    return re.sub(r"^fleet_seam\(\) \{\n.*?^\}\n", "", text, flags=re.S | re.M)


def _sources():
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "--cached", "--others",
                          "--exclude-standard", "ops", "core", "mcp-servers", "plugins"],
                         capture_output=True, text=True, check=True).stdout.split()
    return [p for p in out if p.endswith((".sh", ".py")) and (REPO / p).is_file()]


def test_no_raw_seam_reads_outside_fleet_seam_and_the_inline_blocks():
    raw = re.compile(r"(\$\{?(" + "|".join(SEAMS) + r")\b)|"
                     r"(environ[^\n]{0,40}['\"](" + "|".join(SEAMS) + r")['\"])|"
                     r"(getenv\(\s*['\"](" + "|".join(SEAMS) + r")['\"])")
    offenders = []
    for rel in _sources():
        text = (REPO / rel).read_text(errors="ignore")
        if not any(s in text for s in SEAMS):
            continue
        text = _strip_block(rel, text)
        if rel == "ops/scripts/install/paths.inc.sh":
            text = _strip_fleet_seam(text)
        for m in raw.finditer(text):
            offenders.append(f"{rel}: {m.group(0)}")
    assert offenders == []


def test_fleet_py_reads_no_seams():
    src = (REPO / "ops/scripts/fleet/fleet.py").read_text()
    assert not any(s in src for s in SEAMS)


def test_the_inline_block_markers_exist_once():
    src = (REPO / "ops/scripts/fleet-update.sh").read_text()
    assert src.count("# >>> fleet-inline:bash4-reexec") == 1
    assert src.count("# <<< fleet-inline:bash4-reexec") == 1
    inst = (REPO / "ops/install/install.sh").read_text()
    assert inst.count("# >>> fleet-inline:pre-clone") == 1
    assert inst.count("# <<< fleet-inline:pre-clone") == 1


@pytest.mark.parametrize("rel", TOUCHED_SH)
def test_touched_shell_is_bash32_clean(rel):
    # Comment lines are prose ("no mapfile, no ${v,,}"), not code.
    text = "\n".join(l for l in (REPO / rel).read_text().splitlines()
                     if not l.lstrip().startswith("#"))
    hits = [p for p in BASH4_ONLY if re.search(p, text)]
    assert hits == [], f"{rel}: bash-4-only construct(s) {hits}"


@pytest.mark.parametrize("rel", TOUCHED_SH + ["ops/scripts/fleet-update.sh"])
def test_parses_under_both_bashes(rel):
    for interp in ("bash", BASH32):
        if not interp:
            continue
        r = subprocess.run([interp, "-n", str(REPO / rel)], capture_output=True, text=True)
        assert r.returncode == 0, f"{interp} -n {rel}: {r.stderr}"


def test_every_repo_invocation_of_fleet_update_uses_a_known_flag():
    """fleet-update.sh exits 2 on an unknown option (plan U1), so a caller passing a
    retired flag (cron, hook, doctor fix text) would stop deploying. Every literal
    flag written after the script name in the tree must be one the parser accepts."""
    import re
    import subprocess
    fu = (REPO / "ops/scripts/fleet-update.sh").read_text()
    parser = fu[fu.index('for arg in "$@"; do'):]
    parser = parser[:parser.index("done")]
    known = set(re.findall(r"^\s*(--[a-z][a-z-]*)(?:\|-h)?\)", parser, re.M)) | {"--help"}
    # Value-bearing options use shell case patterns such as --pinned-tip=*.
    with_value = set(re.findall(r"^\s*(--[a-z][a-z-]*)=\*\)", parser, re.M))
    assert {"--no-wire", "--dry-run", "--status", "--delta"} <= known
    files = subprocess.run(["git", "-C", str(REPO), "ls-files", "ops", "tests", "AGENTS.md",
                            "README.md", "docs/runbooks"], capture_output=True, text=True,
                           check=True).stdout.split()
    bad = []
    for rel in files:
        p = REPO / rel
        if p.suffix not in (".sh", ".py", ".md", ".mjs", ".ts", ".yaml", ".yml", ""):
            continue
        try:
            text = p.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for m in re.finditer(r"fleet-update\.sh[\"']?((?:\s+--[a-z][a-z-]*)+)", text):
            for flag in m.group(1).split():
                if flag not in known and not (flag in with_value and text.startswith("=", m.end())):
                    bad.append(f"{rel}: {flag}")
    assert bad == [], bad
