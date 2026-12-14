"""A host-service failure (nginx cert) must not block an unrelated push; the rest still must."""
import io
import re
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
from fleet_doctor import results as R  # noqa: E402

PRE_PUSH = REPO / "ops" / "scripts" / "pre-push-pull"
DOGFOOD = REPO / "ops" / "scripts" / "fleet-dogfood.sh"


def doctor_output(*fails):
    res = R.Results()
    for name in fails:
        res.add(name, "FAIL", "boom")
    buf = io.StringIO()
    with redirect_stdout(buf):
        res.print_summary(compact=True)
    return buf.getvalue()


def gate_count(output, script=PRE_PUSH):
    """A gate's own counting expression, lifted from the script."""
    src = script.read_text()
    expr = re.search(
        r"_(?:DOCTOR|DOGFOOD)_FAILS=\$\(echo \"\$DOCTOR_OUT(?:PUT)?\" \| (grep .*?) \|\| true\)", src)
    expr = expr.group(1)
    r = subprocess.run(["bash", "-c", f"{expr}"], input=output, capture_output=True, text=True)
    return int((r.stdout.strip() or "0"))


def test_nginx_failures_do_not_count_toward_the_push_gate():
    out = doctor_output("Nginx SSL cert", "Nginx SSL key", "Nginx syntax")
    assert R.PUSH_EXEMPT_MARKER in out and out.count("❌") >= 3      # still shown as failures
    assert gate_count(out) == 0


def test_a_governance_failure_still_blocks():
    out = doctor_output("Nginx SSL cert", "Orphan-cycle resolution")
    assert gate_count(out) == 1


def test_a_deploy_failure_still_blocks():
    assert gate_count(doctor_output("Checksum: loop-gov-mcp.py")) == 1


def test_the_marker_in_the_gate_matches_the_doctors():
    assert R.PUSH_EXEMPT_MARKER.replace("[", r"\[").replace("]", r"\]") in PRE_PUSH.read_text()


def test_dogfood_applies_the_same_exemption():
    out = doctor_output("Nginx SSL cert", "Nginx syntax")
    assert gate_count(out, DOGFOOD) == 0
    assert gate_count(doctor_output("Nginx SSL cert", "Orphan-cycle resolution"), DOGFOOD) == 1
