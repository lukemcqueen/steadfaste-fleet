"""Prove the cron-manifest.yaml schedules agree with the installer create_cron
blocks for every cron they both declare.

The manifest (ops/install/cron-manifest.yaml) is the declarative source of
truth; the installers (install-crons.sh / install-orch-crons.sh /
install-dream-crons.sh) independently carry `create_cron "NAME" "BASE-SCHEDULE"`
blocks. A schedule edited in one but not the other silently re-installs the
old cadence on the next fleet-update, so a drift here is a real bug.

Both sides are parsed as TEXT (no yaml dependency), mirroring the
test_retired_orch_crons.py convention. The BASE schedule is compared — the
per-host minute stagger (cksum(hostname:cron-name) % 60) is applied at install
time, not baked into either source, so the two literals must be equal.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "ops" / "install" / "cron-manifest.yaml"
INSTALLERS = [
    REPO / "ops" / "scripts" / "install-crons.sh",
    REPO / "ops" / "scripts" / "install" / "install-orch-crons.sh",
    REPO / "ops" / "scripts" / "install" / "install-dream-crons.sh",
]


def _manifest_schedules() -> dict[str, str]:
    """name -> schedule, parsed from the manifest (text, no yaml)."""
    schedules: dict[str, str] = {}
    name: str | None = None
    for line in MANIFEST.read_text().splitlines():
        m = re.match(r"^- name:\s*(\S+)", line)
        if m:
            name = m.group(1)
            continue
        s = re.match(r"^\s+schedule:\s*'?\"?([^'\"]+)'?\"?\s*$", line)
        if s and name and name not in schedules:
            schedules[name] = s.group(1).strip()
    return schedules


def _installer_schedules() -> dict[str, str]:
    """name -> BASE schedule, parsed from the installers' create_cron blocks.

    The create_cron call always carries the name and schedule as the first two
    quoted args on the SAME line (`create_cron "name" "schedule" \\`), so a
    line-anchored regex is sufficient and immune to the multi-line prompt body.
    """
    schedules: dict[str, str] = {}
    for path in INSTALLERS:
        for line in path.read_text().splitlines():
            m = re.match(r'\s*create_cron\s+"([^"]+)"\s+"([^"]+)"', line)
            if m:
                schedules[m.group(1)] = m.group(2)
    return schedules


def test_shared_crons_have_matching_manifest_and_installer_schedules():
    manifest = _manifest_schedules()
    installer = _installer_schedules()
    shared = set(manifest) & set(installer)
    assert shared, "no shared names — a parser is broken or the two sources are disjoint"
    drift = {n: (manifest[n], installer[n]) for n in shared if manifest[n] != installer[n]}
    assert not drift, f"manifest ↔ installer schedule drift: {drift}"


def test_the_consolidated_workday_crons_are_two_a_day():
    """Guard the cadence-policy consolidation: the fixer and bus inbox jobs are
    a single 08/20 weekday job each — no three-job trio, no midday slot."""
    installer = _installer_schedules()
    assert installer.get("agent-fixer-workday") == "0 8,20 * * 1-5"
    assert installer.get("fleet-bus-workday") == "0 8,20 * * 1-5"
    assert "agent-fixer-evening" not in installer
    assert "agent-fixer-overnight" not in installer
    assert "fleet-bus-evening" not in installer
    assert "fleet-bus-overnight" not in installer


def _create_cron_line_count() -> int:
    """Total `create_cron "…"` invocation lines across the installers."""
    n = 0
    for path in INSTALLERS:
        n += len(re.findall(r'\s*create_cron\s+"', path.read_text()))
    return n


def test_every_create_cron_line_carries_its_schedule():
    """Edge case: the installer parser is line-anchored, so a create_cron whose
    schedule is written on the NEXT line would be silently missed (the name
    simply never enters _installer_schedules). Guard that every invocation line
    actually produced a (name, schedule) pair — a mismatch means a bare
    ``create_cron "x"`` line went unparsed and the coverage is a false green."""
    parsed = len(_installer_schedules())
    total = _create_cron_line_count()
    assert total == parsed, (
        f"{total - parsed} create_cron line(s) carry no inline schedule — "
        "the line-anchored regex missed them and the coverage over-reports"
    )


def test_every_installer_cron_is_declared_in_the_manifest():
    installer = set(_installer_schedules())
    manifest = set(_manifest_schedules())
    missing = sorted(installer - manifest)
    assert not missing, f"installer crons with no manifest entry (orphans): {missing}"


def _manifest_naive_entries() -> dict[str, dict]:
    """name -> {no_agent, script, model}, parsed from the manifest (text, no yaml)."""
    entries: dict[str, dict] = {}
    name: str | None = None
    for line in MANIFEST.read_text().splitlines():
        m = re.match(r"^- name:\s*(\S+)", line)
        if m:
            name = m.group(1)
            entries[name] = {"no_agent": False, "script": "", "model": ""}
            continue
        if not name:
            continue
        f = re.match(r"^\s+(no_agent|script|model):\s*'?\"?(.*?)'?\"?\s*$", line)
        if f:
            key, val = f.group(1), f.group(2).strip()
            entries[name][key] = (val == "true") if key == "no_agent" else val
    return entries


def test_every_manifest_cron_is_created_by_something():
    """Every manifest cron must be owned by a declared mechanism.

    Ownership has exactly two sources: an installer `create_cron` block, or the
    standalone fleet cron bridge (S2a), which hosts **simple `no_agent` jobs**
    on user-scope systemd timers and REMOVES the Hermes entry so one scheduler
    owns each job. A bridged cron therefore legitimately has no `create_cron` —
    and `cron_manifest.py::_bridge_owned()` (plus the doctor's own checks) apply
    that same exemption, which is why this test must too. Measured 2026-11-17:
    agent-hermes-update and agent-remediate-apply were reported here while both
    are bridge-owned, i.e. the test was the stale side.

    The strict half is the part the bridge can never cover: the generator only
    bridges `no_agent` script jobs (`fleet-bus-bridge-generate.py::job_is_simple`
    requires no_agent + script + no context_from/continuity/model), so an
    LLM-driven manifest cron MUST have an installer. That assertion is the one
    that stays tight.
    """
    installer = set(_installer_schedules())
    entries = _manifest_naive_entries()

    # Half 1 (strict): an LLM cron cannot be bridge-hosted, so it needs an installer.
    llm_missing = sorted(
        n for n, e in entries.items()
        if not e["no_agent"] and n not in installer
    )
    assert not llm_missing, (
        "LLM-driven manifest crons with no installer create_cron — the bridge "
        f"can never create these (it only hosts simple no_agent jobs): {llm_missing}"
    )

    # Half 2: a no_agent cron with no installer is acceptable ONLY if it is
    # bridge-eligible by the generator's own predicate.
    bridged = sorted(
        n for n, e in entries.items()
        if e["no_agent"] and n not in installer
    )
    not_bridgeable = sorted(
        n for n in bridged
        if not entries[n]["script"] or entries[n]["model"]
    )
    assert not not_bridgeable, (
        "no_agent manifest crons with no installer AND not bridge-eligible "
        "(needs a non-empty script and no model pin, per job_is_simple): "
        f"{not_bridgeable}"
    )


def _manifest_prompt(text: str, name: str) -> str:
    """One cron's prompt from the manifest's single-quoted YAML (text, no yaml)."""
    block = text.split(f"- name: {name}\n", 1)[1].split("\n- name: ", 1)[0]
    raw = re.search(r"^  prompt: '((?:[^']|'')*)'$", block, re.M).group(1)
    # YAML folding: n blank lines are n newlines, and the indent is not content.
    folded = re.sub(r"\n((?:[ \t]*\n)+)[ \t]*", lambda m: "\n" * m.group(1).count("\n"), raw)
    return folded.replace("''", "'")


def _installer_prompt(text: str, name: str) -> str:
    """One cron's prompt from its create_cron call (4th argument, bash double-quoted)."""
    raw = re.search(rf'create_cron "{name}" "[^"]*" \\\n\s*"[^"]*" \\\n\s*"((?:[^"\\]|\\.)*)"',
                    text, re.S).group(1)
    return re.sub(r'\\([$`"\\])', r"\1", raw)


def test_memory_pruning_prompt_is_the_same_in_both_sources():
    """A one-sided edit makes the two installers rewrite the live job in turn."""
    manifest = _manifest_prompt(MANIFEST.read_text(), "agent-memory-pruning")
    installer = _installer_prompt(INSTALLERS[0].read_text(), "agent-memory-pruning")
    assert len(manifest) > 500
    assert manifest == installer


def _pruning_prompt_problems(prompt: str) -> list[str]:
    """Why this prompt would send the agent looking for files or let it invent a report."""
    problems = []
    if re.search(r"\bRead MEMORY\.md|project roots|~/\.hermes", prompt):
        problems.append("tells the agent to find memory files")
    if "`memory` tool is the ONLY way" not in prompt:
        problems.append("does not name the memory tool as the only way to write")
    if "[CRON_FAILURE]" not in prompt:
        problems.append("has no way to report a refused write as a failure")
    if re.search(r"\$\d|/run\b", prompt):
        problems.append("hardcodes a model cost")
    return problems


def test_memory_pruning_prompt_works_through_the_memory_tool():
    """2026-12-21: "read … from project roots" became a 50-minute search of the whole home
    directory and a failed run; the week before, the run made up its numbers."""
    old = ("Read MEMORY.md, USER.md from the active profile and project roots. Prune stale "
           "entries.\n\n📊 deepseek-v4-flash (deepseek) | $0.006/run")
    assert len(_pruning_prompt_problems(old)) == 4  # known-bad: the check can fail
    assert _pruning_prompt_problems(
        _manifest_prompt(MANIFEST.read_text(), "agent-memory-pruning")) == []


def test_the_parsers_return_the_full_surface():
    """Non-vacuity: a broken regex (or an emptied manifest) must read as a
    failure, not as a green 'no drift' over an empty set."""
    assert len(_manifest_schedules()) >= 50, "manifest parser returned a suspiciously small set"
    assert _create_cron_line_count() >= 50, "installer parser returned a suspiciously small set"

def _installer_minute(line: str, host: str, name: str, tmp_path: Path) -> str:
    """Run the installer's own stagger line on a host called `host`."""
    fake = tmp_path / "hostname"
    fake.write_text(f"#!/bin/sh\necho {host}\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", "-c", f'name="$1"; {line}; printf %s "$_minute"', "_", name],
                         env=env, capture_output=True, text=True, timeout=20, check=True)
    return out.stdout


@pytest.mark.parametrize("host", ["LAM2", "esther"])
def test_installer_and_manifest_pick_the_same_minute(host, tmp_path, monkeypatch):
    """The installer hashed the hostname with its capitals, the checker without, so a host
    named LAM2 got four crons the doctor called drifted and refused every push."""
    sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
    import cron_manifest
    # Both sides read the same fake `hostname`, so either one changing its rule fails here.
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    lines = [ln.strip() for ln in INSTALLERS[0].read_text().splitlines()
             if ln.strip().startswith("_minute=")]
    assert len(lines) == 1, lines
    for name in ("agent-fixer-workday", "fleet-bus-workday", "agent-memory-pruning"):
        assert _installer_minute(lines[0], host, name, tmp_path) == cron_manifest._stagger_minute(name)
    raw = lines[0].replace(" | tr '[:upper:]' '[:lower:]'", "")
    assert raw != lines[0], "known-bad control: the lowercase step is gone"
    if host != host.lower():
        assert _installer_minute(raw, host, name, tmp_path) != cron_manifest._stagger_minute(name)
