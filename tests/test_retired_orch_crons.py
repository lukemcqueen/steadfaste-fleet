#!/usr/bin/env python3
"""A retired cron must be removed on EVERY surface — and stay removed.

Regression (Luke, 2026-10-02: "why do we still see these? Please remove them as
they are done: cron:orch-task-board-digest"). The job was gone from jobs.json and
from every cron listing, yet kept firing daily: it ran from a SYSTEMD TIMER the
cron-bridge generator had created, and the generator has no prune step.

This pins the removal of `orch-task-board-digest` and, more importantly, the
INTENTIONAL asymmetry that makes it stick:

  * no create_cron block  -> the installer never recreates the job
  * STILL in the uninstall array -> every host that still carries it removes it
  * no cron-manifest entry -> the manifest check does not expect it
  * the installer stays syntactically valid (a comment placed inside a
    backslash-continued list swallows the continuation and breaks the script —
    hit for real while making this change)

Run: python3 -m pytest tests/test_retired_orch_crons.py -q
"""
import os
import re
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_INSTALLER = _REPO / "ops" / "scripts" / "install" / "install-orch-crons.sh"
_MANIFEST = _REPO / "ops" / "install" / "cron-manifest.yaml"

RETIRED = "orch-task-board-digest"


def _text(path: Path) -> str:
    return path.read_text()


def test_the_retired_cron_has_no_create_block():
    """Nothing recreates it: a create_cron block would re-arm the job."""
    body = _text(_INSTALLER)
    assert f'create_cron "{RETIRED}"' not in body, (
        f"{RETIRED} still has a create_cron block — the next install recreates the job")


def test_the_retired_cron_stays_in_the_uninstall_array():
    """The asymmetry is deliberate: this entry is what removes it on other hosts.

    Removing it here would leave the job running on every host that still has it.
    """
    body = _text(_INSTALLER)
    assert f'"{RETIRED}"' in body, (
        f"{RETIRED} is missing from the uninstall array — hosts that still carry the "
        "job would never clean it up")


def test_the_retired_cron_is_absent_from_the_manifest():
    assert f"- name: {RETIRED}" not in _text(_MANIFEST), (
        f"{RETIRED} is still in cron-manifest.yaml — the manifest check will expect it")


def test_the_installer_is_syntactically_valid():
    """Runnable proof that the edited installer still parses."""
    r = subprocess.run(["bash", "-n", str(_INSTALLER)], capture_output=True, text=True)
    assert r.returncode == 0, f"bash -n failed:\n{r.stdout}\n{r.stderr}"


def test_the_manifest_check_accepts_the_retirement(monkeypatch):
    """The manifest check stays green with the entry dropped — and a host that
    still carries the retired job is told about it (ORPHAN), so it gets removed.

    Hermetic (2026-12-03): this used to run `--check` against THIS host's real
    jobs.json, so any unrelated drift on the host (an operator-created
    orch-model-market-scan with no manifest row) failed it. The check's own
    functions run here against a synthetic live set built from the manifest.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cron_manifest_retired", _REPO / "ops" / "scripts" / "manage" / "cron_manifest.py")
    cm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cm)
    monkeypatch.setattr(cm, "_bridge_owned", lambda: set())
    in_scope = [c for c in cm.load_manifest() if c.get("name") and cm.is_in_scope(c)]

    def live_set(extra=()):
        live = {}
        for c in in_scope:
            d = cm.desired_state(c)
            d["name"] = c["name"]
            d["schedule"] = {"kind": "cron", "expr": d["schedule"], "display": d["schedule"]}
            live[c["name"]] = d
        for n in extra:
            live[n] = {"name": n}
        return live

    monkeypatch.setattr(cm, "load_live_jobs", lambda: live_set())
    drifted, missing, orphans = cm.check_drift()
    assert not missing and not orphans, (missing, orphans)
    assert RETIRED not in {c.get("name") for c in cm.load_manifest()}

    monkeypatch.setattr(cm, "load_live_jobs", lambda: live_set([RETIRED]))
    _, _, orphans = cm.check_drift()
    assert orphans == [RETIRED], "a host still carrying the retired job must be told"


def test_no_comment_inside_the_backslash_continued_uninstall_list():
    """Control for the bash pitfall: a comment inside the list breaks the script.

    The list is a backslash-continued `for job in \\` sequence; bash strips the
    continuation BEFORE comment processing, so `"a" \\` + `# note` + `"b"` becomes
    two commands and a syntax error.
    """
    lines = _text(_INSTALLER).splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip().startswith("for job in \\"))
    end = next(i for i in range(start, len(lines)) if lines[i].rstrip().endswith("; do"))
    for i in range(start + 1, end):
        assert not lines[i].strip().startswith("#"), (
            f"comment inside the uninstall list at line {i + 1} — this breaks the "
            "backslash continuation (put it above the `for` instead)")


def test_uninstall_block_comes_after_its_functions_and_before_install():
    """Regression: the $UNINSTALL block used to sit at the TOP of the script,
    calling remove_cron/cron_exists before their definitions — a silent
    no-op where bash hit `remove_cron: command not found`, the old `|| true`
    swallowed it, and "Uninstall complete" printed while nothing was removed.

    Asserts from the installer's own structure:
      * remove_cron() and cron_exists() are DEFINED before `if $UNINSTALL`.
      * the uninstall block runs BEFORE the first create_cron CALL (so
        --uninstall exits before any install work).
    """
    lines = _text(_INSTALLER).splitlines()
    def first(pred):
        return next(i for i, l in enumerate(lines) if pred(l))
    rm = first(lambda l: l.strip().startswith("remove_cron() {"))
    ce = first(lambda l: l.strip().startswith("cron_exists() {"))
    uninst = first(lambda l: l.strip() == "if $UNINSTALL; then")
    call = first(lambda l: l.strip().startswith('create_cron "'))
    assert rm < uninst, "remove_cron() defined AFTER the uninstall block — command-not-found"
    assert ce < uninst, "cron_exists() defined AFTER the uninstall block — command-not-found"
    assert uninst < call, "uninstall block AFTER the first create_cron call — install runs first"
