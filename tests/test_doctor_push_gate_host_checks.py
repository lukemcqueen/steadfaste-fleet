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
    assert R.PUSH_EXEMPT_MARKER in out          # still shown, and labelled as host-only
    assert gate_count(out) == 0


def test_a_host_service_problem_is_a_warning_not_a_failure():
    """F10: a missing cert prints no failure glyph, is not counted as a failure, exits clean."""
    res = R.Results()
    for name in ("Nginx SSL cert", "Nginx SSL key", "Nginx syntax"):
        res.add(name, "FAIL", "boom")
    assert (res.fail_count, res.warn_count) == (0, 3)
    assert all(c["status"] == "WARN" for c in res.checks)
    buf = io.StringIO()
    with redirect_stdout(buf):
        res.print_summary(compact=True)
    assert "❌" not in buf.getvalue()
    assert "Overall: WARNING" in buf.getvalue()


def test_a_real_failure_next_to_a_host_service_one_is_still_a_failure():
    """Known-bad: the downgrade must not leak to any other check."""
    res = R.Results()
    res.add("Nginx SSL cert", "FAIL", "boom")
    for name in ("Orphan-cycle resolution", "Checksum: write-gate.py", "Deploy sync", "PENDING cycles"):
        res.add(name, "FAIL", "boom")
    assert res.fail_count == 4 and res.warn_count == 1
    buf = io.StringIO()
    with redirect_stdout(buf):
        res.print_summary(compact=True)
    assert buf.getvalue().count("❌") >= 5 and "Overall: FAILING" in buf.getvalue()


def test_a_host_service_pass_stays_a_pass():
    res = R.Results()
    res.add("Nginx SSL cert", "PASS", "ok")
    assert (res.pass_count, res.warn_count, res.fail_count) == (1, 0, 0)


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
