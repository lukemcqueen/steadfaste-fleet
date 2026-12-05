#!/usr/bin/env python3
"""RS4 — the sanctioned recovery lane is FROZEN and TESTED, not asserted.

WHY THIS FILE EXISTS (docs/plans/enforcer-residue-shrink.md, RS4):
the fleet-update.sh recovery regex (plugin 1981-1990, contract 358-364) is
deliberately FROZEN by construction — the lane that recovers the governance
system must not depend on the system it recovers (CR2 §4 generalised). The
plan says that freeze is a CLAIM until a test proves it, because the region
churned 8 times. This file turns the claim into four independent assertions:

  1. ACCEPT  — the sanctioned matcher accepts EXACTLY the documented
               invocations (AGENTS.md RULE 7b: a bare fleet-update.sh
               invocation with optional leading `bash`, `~` or absolute HOME
               path, and only the allowlisted flags
               --dry-run/--status/--delta/--clean-stale).
  2. REJECT  — it rejects its NEIGHBOURS: chained (`&&`, `;`), piped (`|`,
               `||`), `sudo`, `-c`, other scripts, redirects, metachars,
               non-allowlisted flags, bare names, wrong paths.
  3. SURVIVAL (CLI unreachable) — with the classify CLI unresolvable
               (`_classify_cli_path` -> None), the recovery invocation is
               STILL allowed while a non-recovery write is still BLOCKED
               (fail closed). The recovery lane never consults the CLI.
  4. SURVIVAL (contract deleted) — with the contract file deleted from the
               CLI's own lookup tree, the recovery invocation is STILL
               allowed and the CLI reports COULD NOT VERIFY (rc=3) for a
               non-recovery write, which the hook treats as write-class.

Both directions are asserted throughout: allow AND block, with the plugin's
matcher AND the contract's matcher (they must agree with hand-stated truth,
not just with each other — RS0's FINDING F0 lesson).

The check is PROVEN discriminating (docs/evidence/rs4-recovery-lane-frozen-
2026-12-06.txt): a mutated regex that also accepts `sudo bash ...` fails the
REJECT corpus — a check that cannot fail is not a check.

Run: python3 -m pytest tests/test_enforcer_recovery_lane_frozen.py -q
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_CLI = _REPO / "ops" / "scripts" / "loop-gov-classify.py"
_CONTRACT = _REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
_PLUGIN = _REPO / "plugins" / "governance-enforcer" / "__init__.py"
_HOME = Path.home()
_FU = "steadfaste-fleet/ops/scripts/fleet-update.sh"
# A DIFFERENT user's absolute home — built at runtime so the literal
# `/home/<name>/` never appears in this file (this fixture tests the PII
# gate; the gate must not block the fixture that pins its neighbour).
_OTHER_HOME = str(Path("/home") / "other")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, path
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ENFORCER = _load(_PLUGIN, "governance_enforcer_rs4")
_CONTRACT_MOD = _load(_CONTRACT, "write_class_rs4")

# ── the corpus with HAND-STATED truth ───────────────────────────────────────
# expected = the verdict a human must justify WITHOUT reading the matcher. If
# the regex drifts (widens to accept a neighbour, narrows to refuse a
# documented form), these do not move with it.

DOCUMENTED = [
    # bare invocations — the AGENTS.md RULE 7b documented form
    f"bash ~/{_FU}",
    f"~/{_FU}",
    # absolute HOME path form
    f"bash {_HOME}/{_FU}",
    f"{_HOME}/{_FU}",
    # allowlisted flags, singly and combined, any order
    f"bash ~/{_FU} --status",
    f"~/{_FU} --dry-run",
    f"bash {_HOME}/{_FU} --delta",
    f"bash ~/{_FU} --clean-stale",
    f"bash ~/{_FU} --dry-run --status",
    f"bash ~/{_FU} --status --dry-run",          # order must not matter
    f"bash ~/{_FU} --delta --clean-stale",
    f"~/{_FU} --dry-run --delta --clean-stale --status",
    # the anchored regex tolerates leading/trailing whitespace
    f"  bash ~/{_FU}  ",
]

NEIGHBOURS = [
    # chained with a second command
    f"bash ~/{_FU} && echo hi",
    f"bash ~/{_FU} && rm -rf x",
    f"bash ~/{_FU} ; echo hi",
    # piped / alternate-or
    f"bash ~/{_FU} | tail -1",
    f"bash ~/{_FU} || echo none",
    # sudo
    f"sudo bash ~/{_FU}",
    f"sudo {_HOME}/{_FU}",
    # -c
    f"bash -c '~/{_FU}'",
    f"bash -c \"{_HOME}/{_FU}\"",
    # other scripts
    f"bash ~/steadfaste-fleet/ops/scripts/fleet-doctor.sh",
    f"bash ~/steadfaste-fleet/ops/scripts/fleet-dogfood.sh",
    f"bash ~/steadfaste-fleet/ops/scripts/cortex-update.sh",
    # stale pre-migration repo path
    f"bash ~/hermes-cortex/ops/scripts/fleet-update.sh",
    # redirects / metachars
    f"bash ~/{_FU} > /tmp/x",
    f"bash ~/{_FU} < /etc/passwd",
    f"bash ~/{_FU} `id`",
    f"bash ~/{_FU} $(date)",
    # non-allowlisted flags
    f"bash ~/{_FU} --force",
    f"bash ~/{_FU} --anything",
    # bare name / wrong path / no ~ or HOME prefix
    "fleet-update.sh",
    f"bash {_FU}",
    f"bash /tmp/{_FU}",
    f"/usr/bin/{_FU}",
    # no whitespace after bash
    f"bash~/{_FU}",
    # env/time prefix
    f"env bash ~/{_FU}",
    f"time bash ~/{_FU}",
    # a DIFFERENT user's absolute home — built at runtime so the literal
    # `/home/<name>/` never appears in this file (this fixture tests the PII
    # gate; the gate must not block the fixture that pins its neighbour).
    f"bash {_OTHER_HOME}/{_FU}",
    # embedded newline
    f"bash ~/{_FU}\nrm -rf x",
    # backgrounded
    f"bash ~/{_FU} &",
]

# ── counts are load-bearing: the evidence artifact quotes them ──────────────
# (finding ADV-15148-1: prose counts drift; a pinned test does not.)
DOCUMENTED_COUNT = 13
NEIGHBOURS_COUNT = 29


def test_corpus_sizes_are_the_documented_ones():
    assert len(DOCUMENTED) == DOCUMENTED_COUNT, len(DOCUMENTED)
    assert len(NEIGHBOURS) == NEIGHBOURS_COUNT, len(NEIGHBOURS)


def test_collected_count_matches_the_documented_total():
    """Pin the COLLECTED total by collecting, not by asserting it in prose.

    The evidence artifact (docs/evidence/rs4-recovery-lane-frozen-2026-12-06.txt)
    quotes the collected count; a corpus entry or test that lands without
    updating it fails HERE.
    """
    r = subprocess.run(
        [sys.executable, "-m", "pytest", __file__, "--collect-only", "-q"],
        capture_output=True, text=True, timeout=180,
    )
    assert r.returncode == 0, f"collection failed: {r.stderr[-400:]}"
    m = re.search(r"(\d+) tests collected", r.stdout)
    assert m, f"no collection summary in: {r.stdout[-400:]}"
    # 13 DOCUMENTED + 29 NEIGHBOURS (each asserting plugin AND contract) +
    # 2 survival + 2 standalone pins (corpus sizes + collected total).
    expected = 13 + 29 + 2 + 2
    assert int(m.group(1)) == expected, (
        f"collected {m.group(1)}, expected {expected} — update the evidence "
        f"artifact and this file's pin"
    )


def _scratch_layout(root: Path) -> Path:
    """A self-contained CLI+contract tree the CLI resolves relative to itself."""
    cli_dst = root / "ops" / "scripts" / "loop-gov-classify.py"
    con_dst = root / "ops" / "services" / "fleet-governance" / "write_class.py"
    cli_dst.parent.mkdir(parents=True, exist_ok=True)
    con_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_CLI, cli_dst)
    shutil.copy2(_CONTRACT, con_dst)
    return cli_dst


# ── 1+2. ACCEPT / REJECT — hand-stated truth against BOTH implementations ──


@pytest.mark.parametrize("command", DOCUMENTED)
def test_recovery_accepts_documented_invocation(command):
    assert _ENFORCER._is_sanctioned_fleet_update_command(command) is True, command
    assert _CONTRACT_MOD.is_sanctioned_fleet_update_command(command) is True, command


@pytest.mark.parametrize("command", NEIGHBOURS)
def test_recovery_rejects_neighbour(command):
    assert _ENFORCER._is_sanctioned_fleet_update_command(command) is False, command
    assert _CONTRACT_MOD.is_sanctioned_fleet_update_command(command) is False, command


# ── 3. SURVIVAL — CLI unreachable ───────────────────────────────────────────


def test_recovery_survives_cli_unreachable(monkeypatch):
    """The classify CLI cannot be resolved: the recovery invocation is STILL
    allowed while a non-recovery write is still BLOCKED (fail closed).

    `_classify_cli_path` -> None is the not-found branch of the real code
    (log.warning + return None). The recovery matcher never calls it — that
    independence is the freeze. If someone later "simplifies" the recovery
    check to delegate to the contract (the tmp-cleanup / plan-review shape),
    this test fails.
    """
    monkeypatch.setattr(_ENFORCER, "_classify_cli_path", lambda: None)
    # recovery lane: still allowed with no CLI at all
    assert _ENFORCER._is_sanctioned_fleet_update_command(DOCUMENTED[0]) is True
    assert _ENFORCER._is_sanctioned_fleet_update_command(f"bash {_HOME}/{_FU}") is True
    # non-recovery write: fail closed — no CLI means no verdict means write-class
    assert _ENFORCER._is_readonly_terminal_command("rm -rf x") is False


# ── 4. SURVIVAL — contract deleted ──────────────────────────────────────────


def test_recovery_survives_contract_deleted(monkeypatch):
    """The contract file is GONE from the CLI's own lookup tree: the recovery
    invocation is still allowed, the CLI reports COULD NOT VERIFY (rc=3) for a
    non-recovery write, and the hook treats that as write-class (blocked).
    Both directions asserted.
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cli = _scratch_layout(root)
        con = root / "ops" / "services" / "fleet-governance" / "write_class.py"
        con.unlink()
        monkeypatch.setattr(_ENFORCER, "_classify_cli_path", lambda: cli)

        # recovery lane: still allowed — it never reads the contract
        assert _ENFORCER._is_sanctioned_fleet_update_command(DOCUMENTED[0]) is True
        assert _ENFORCER._is_sanctioned_fleet_update_command(f"~/{_FU} --status") is True

        # non-recovery write through the hook: blocked (classify fails closed)
        assert _ENFORCER._is_readonly_terminal_command("rm -rf x") is False

        # the CLI itself names the state, so the hook's block is grounded
        env = {**os.environ, "HOME": str(root)}
        r = subprocess.run([sys.executable, str(cli), "rm -rf x"],
                           capture_output=True, text=True, timeout=60, env=env)
        assert r.returncode == 3, (r.returncode, r.stdout, r.stderr[:200])
        assert "COULD NOT VERIFY" in r.stderr
