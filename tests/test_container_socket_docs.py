"""Pin the container-socket-isolation skill's claims to the repo and the plan.

The skill tells every agent what is done and what is not. A status table that
drifts from reality would tell agents a protection exists when it does not, so
this test derives each claim from the artifacts and the plan.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "security" / "container-socket-isolation" / "SKILL.md"
PLAN = REPO / "docs" / "plans" / "container-socket-isolation.md"
AGENTS = REPO / "AGENTS.md"

# What each "implemented" row must point at.
ARTIFACTS = {
    "Probe + evidence": ["ops/scripts/security/container_socket_probe.py",
                         "ops/scripts/security/capture_container_socket_evidence.py",
                         "docs/evidence/container-socket-isolation-2026-12-04.md"],
    "A4 ratchet": ["ops/scripts/security/docker_callers.py",
                   "ops/scripts/security/docker-callers.allow"],
    "B3 doctor checks": ["ops/scripts/manage/fleet_doctor/container_socket.py"],
    "A2 `--check`": ["ops/scripts/security/pg_role_access.py"],
}
NOT_IMPLEMENTED = {"A1", "A2 `--apply`", "A3", "B1", "B2"}


def _table():
    rows = {}
    for line in SKILL.read_text().splitlines():
        m = re.match(r"^\|\s*([^|]+?)\s*\|\s*[^|]*\|\s*[^|]*\|\s*([^|]+?)\s*\|$", line)
        if m and m.group(1) not in ("Step", "---"):
            rows[m.group(1)] = m.group(2)
    return rows


def test_every_implemented_row_names_existing_artifacts():
    rows = _table()
    implemented = {k for k, v in rows.items() if v == "implemented"}
    assert implemented == set(ARTIFACTS), implemented
    for step, paths in ARTIFACTS.items():
        for p in paths:
            assert (REPO / p).is_file(), f"{step}: {p} missing"


def test_not_implemented_rows_match_the_plan():
    rows = _table()
    skill_not = {k for k, v in rows.items() if v.startswith("not implemented")}
    assert skill_not == NOT_IMPLEMENTED, skill_not
    plan = PLAN.read_text()
    line = next(ln for ln in plan.splitlines() if "**Not implemented:**" in ln)
    following = plan[plan.index(line):].split("\n  - ", 1)[0]
    for step in ("A1", "A2 `--apply`", "A3", "B1", "B2"):
        assert step in following, f"plan's Not implemented list lacks {step}"
    assert rows.get("B4", "").startswith("open")


def test_a1_a3_really_absent_and_group1_still_uses_docker():
    """While A1/A3 say 'not implemented', group-1 callers must still be in the
    ratchet allowlist (they still shell to docker). When A3 lands, both this
    test and the table change together."""
    allow = (REPO / "ops" / "scripts" / "security" / "docker-callers.allow").read_text()
    for p in ("plugins/mycortex-mem/__init__.py", "plugins/prompt-guard/__init__.py",
              "ops/services/mycortex-mem/store.py"):
        assert p in allow, p


def test_b3_is_wired_and_deployed():
    cli = (REPO / "ops/scripts/manage/fleet_doctor/cli.py").read_text()
    assert "check_container_socket," in cli and "check_docker_caller_ratchet," in cli
    fu = (REPO / "ops/scripts/fleet-update.sh").read_text()
    assert "security/container_socket_probe.py" in fu


def test_agents_md_rule_points_at_existing_skill_and_plan():
    text = AGENTS.read_text()
    rule = next(ln for ln in text.splitlines() if ln.startswith("5. **Agent code never shells to docker"))
    assert "container-socket-isolation" in rule
    assert "docs/plans/container-socket-isolation.md" in rule
    assert SKILL.is_file() and PLAN.is_file()


def test_skill_commands_reference_real_paths():
    text = SKILL.read_text()
    for p in ("scripts/security/container_socket_probe.py", "ops/scripts/security/docker_callers.py",
              "ops/scripts/security/pg_role_access.py", "scripts/fleet-doctor.py"):
        assert p in text, p
    for repo_path in ("ops/scripts/security/docker_callers.py", "ops/scripts/security/pg_role_access.py",
                      "ops/scripts/security/container_socket_probe.py", "ops/scripts/manage/fleet-doctor.py"):
        assert (REPO / repo_path).is_file(), repo_path


def test_restricted_vs_escape_claim_points_at_an_existing_live_test():
    """The skill's pitfall (restricted unit blocked != agents contained) cites
    a live test; that test must exist and assert BOTH halves."""
    text = SKILL.read_text()
    assert "test_container_socket_probe.py::test_live_claims_reproduce" in text
    src = (REPO / "tests" / "test_container_socket_probe.py").read_text()
    body = src[src.index("def test_live_claims_reproduce"):]
    body = body[:body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
    assert "restricted_control_effective" in body
    assert "escape:docker" in body
    assert "[\"no_new_privs\"] == \"0\"" in body          # escape unit dropped NoNewPrivs


def test_recorded_live_run_is_cited_and_present():
    text = SKILL.read_text()
    rec = "docs/evidence/container-socket-isolation-2026-12-04.md"
    assert rec in text
    body = (REPO / rec).read_text()
    assert "## Live re-demonstration test" in body
    assert "Outcome for exactly this test id: **PASSED**" in body
