"""Doctor §6: check_source_dir (resolver `doctor` mode: WARNs, advisory, writes
nothing) and the harness fix text `fleet install <h>`."""
from __future__ import annotations

import json

import pytest

from fleet_fixture import REPO

MANAGE = REPO / "ops" / "scripts" / "manage"
RUN_CHECK = (
    "import json, sys\n"
    f"sys.path.insert(0, {str(MANAGE)!r})\n"
    "from fleet_doctor import checks as C\n"
    "class R:\n"
    "    def __init__(self): self.rows = []\n"
    "    def add(self, n, s, d='', f=''): self.rows.append([n, s, d, f])\n"
    "r = R(); C.check_source_dir(r); print(json.dumps(r.rows))\n"
)


def check(env, **extra):
    before = env.snapshot()
    r = env.run(["python3", "-c", RUN_CHECK], extra_env=extra)
    assert r.returncode == 0, r.stderr[-2000:]
    assert env.snapshot() == before, "the doctor writes nothing"
    return json.loads(r.stdout.strip().splitlines()[-1])


def recorded(env, clone, *, baseline=True, origin="https://github.com/lukemcqueen/steadfaste-fleet.git"):
    st = env.deploy / "state"
    st.mkdir(parents=True, exist_ok=True)
    (st / "source-dir").write_text(f"{clone}\n")
    if baseline:
        (st / "source-dir.install").write_text(f"{clone}\n")
    if origin:
        env.git("-C", str(clone), "remote", "add", "origin", origin)


def statuses(rows):
    return [(r[1], r[2]) for r in rows]


def test_clean_record_passes(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    recorded(fleet_env, clone, origin="git@github.com:LukeMcQueen/steadfaste-fleet.git")
    rows = check(fleet_env)
    assert [r[1] for r in rows] == ["PASS"], rows


def test_record_present_baseline_missing_warns_with_fix(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    recorded(fleet_env, clone, baseline=False)
    rows = check(fleet_env)
    assert any(r[1] == "WARN" and "source-dir.install is missing" in r[2] and
               r[3] == ("verify this path is your steadfaste-fleet clone; the next update "
                        "records the baseline") for r in rows), rows


def test_record_differs_from_baseline_warns(fleet_env):
    x = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    recorded(fleet_env, x)
    (fleet_env.deploy / "state" / "source-dir.install").write_text("/elsewhere\n")
    rows = check(fleet_env)
    assert any("differs from the install baseline" in r[2] for r in rows), rows


def test_non_canonical_origin_warns_unless_listed(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    recorded(fleet_env, clone, origin="https://example.invalid/fork/steadfaste-fleet.git")
    rows = check(fleet_env)
    assert any(r[1] == "WARN" and "is not the canonical repo" in r[2] for r in rows), rows
    rows = check(fleet_env, FLEET_CANONICAL_REMOTES="https://example.invalid/fork/steadfaste-fleet")
    assert [r[1] for r in rows] == ["PASS"], rows


@pytest.mark.parametrize("kind", ["record", "FLEET_REPO"])
def test_invalid_recorded_candidate_is_reported(fleet_env, kind):
    bad = fleet_env.home / "not-a-clone"
    bad.mkdir()
    extra = {}
    if kind == "record":
        st = fleet_env.deploy / "state"
        st.mkdir(parents=True)
        (st / "source-dir").write_text(f"{bad}\n")
    else:
        extra["FLEET_REPO"] = str(bad)
    rows = check(fleet_env, **extra)
    assert rows[0][1] == "WARN" and f"{bad} is not a steadfaste-fleet clone" in rows[0][2]
    assert ("unset FLEET_REPO" if kind == "FLEET_REPO" else "fix or remove") in rows[0][3]


def test_missing_record_warns(fleet_env):
    """No record: the resolver still finds a clone (here: the walk-up from the checks'
    own copy), and the doctor says the record is missing."""
    rows = check(fleet_env)
    assert rows[0][1] == "WARN"
    assert f"no record at {fleet_env.deploy}/state/source-dir" in rows[0][2]


def test_harness_fix_text_names_fleet_install():
    src = (MANAGE / "fleet_doctor" / "checks.py").read_text()
    assert 'f"Run: fleet install {hname}' in src
    cli = (MANAGE / "fleet_doctor" / "cli.py").read_text()
    assert cli.count("check_source_dir") >= 3
