"""Fleet-wide things do not carry the Hermes name (docs/plans/fleet-naming.md)."""
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

SHIMS = ("hermes_models", "hermes_paths", "hermes_tz")
OLD_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:%s)\b" % "|".join(SHIMS), re.M)


def _tracked(*patterns):
    out = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return [REPO / p for p in out.split("\0") if p]


def _production_python():
    return [p for p in _tracked("*.py")
            if p.relative_to(REPO).parts[0] != "tests" and p.is_file()]


def test_no_caller_imports_a_hermes_named_helper():
    shim_files = {REPO / "ops" / "scripts" / f"{name}.py" for name in SHIMS}
    offenders = sorted(
        str(p.relative_to(REPO)) for p in _production_python()
        if p not in shim_files
        and OLD_IMPORT.search(p.read_text(errors="replace"))
        # fleet_lib docstrings show the old import as the thing being replaced
        and p.parent.name != "fleet_lib")
    assert offenders == []


def test_shims_still_work_for_one_release():
    code = ("from hermes_tz import format_timestamp, get_timezone\n"
            "from hermes_paths import ensure_scripts_path\n"
            "from hermes_models import get_model, load_models_env\n")
    subprocess.run(["python3", "-c", code], cwd=REPO / "ops" / "scripts", check=True)
