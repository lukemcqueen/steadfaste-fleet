"""The weekly test audit reports what is new since the last one, and says so when it could not judge."""
import importlib.util
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "scripts" / "quality" / "orch-weekly-test-audit.py"
_spec = importlib.util.spec_from_file_location("orch_weekly_test_audit", SCRIPT)
W = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(W)

BODY = "    total = sum(x * 2 for x in range(10) if x % 3)\n    other = [total, total + 1, total + 2]\n" \
       "    assert other[0] < other[1] < other[2]\n"


def _snap(tests=None, files=None, **over):
    time = {"time": {"total": 100.0, "tests": tests or {}, "files": files or {}}}
    return {"hard": [], "duplicates": [], "scripts": [], "test_functions": 3, **time, **over}


def test_only_real_changes_are_news():
    before = _snap({"a": 4.9, "b": 6.0, "c": 3.0}, {"f": 30.0, "g": 100.0}, duplicates=[["x", "y", "z"]],
                   hard=["zero-test old.py"], scripts=["s.sh"])
    same = _snap({"a": 5.1, "b": 6.5, "c": 4.0}, {"f": 39.0, "g": 115.0}, duplicates=[["x", "y"]],
                 hard=["zero-test old.py"], scripts=["s.sh"])
    assert W.news(same, before) == [], "noise and findings that were there before are not news"
    worse = _snap({"a": 9.0, "new": 5.0}, {"f": 45.0}, duplicates=[["x", "q"]], hard=["zero-test n.py"],
                  scripts=["s.sh", "t.sh"])
    assert dict(W.news(worse, before)) == {
        "Breaks a rule": ["zero-test n.py"],
        "Now 5 s or more": ["9.0 s (was 4.9 s) a", "5.0 s (was under 1 s or is new) new"],
        "Files that grew": ["30 s -> 45 s f"], "Same test twice": ["x = q"], "Test scripts nothing runs": ["t.sh"]}


def test_a_full_audit_first_then_against_the_last_one(tmp_path):
    origin, repo, state = tmp_path / "origin.git", tmp_path / "fleet", tmp_path / "state"
    env = dict(os.environ, HOME=str(tmp_path), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_EMAIL="t@example.com", STEADFASTE_STATE_DIR=str(state), FLEET_POST_LANDING_REPO=str(repo))

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout

    def land(files):
        for name, text in files.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text)
        git("add", ".")
        git("commit", "-q", "-m", "x")
        git("push", "-q", "origin", "HEAD:main")

    def run():
        return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=100)

    def timed(**secs):
        (state / "post-landing").mkdir(parents=True, exist_ok=True)
        (state / "post-landing" / "timings.xml").write_text("<testsuites><testsuite>" + "".join(
            f'<testcase classname="tests.test_a" name="{n}" time="{s}"/>' for n, s in secs.items())
            + "</testsuite></testsuites>")

    repo.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], env=env, check=True)
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", str(origin))
    land({"tests/test_a.py": f"def test_one():\n{BODY}"})
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert "First audit" in first.stdout and "speed was not judged" in first.stdout

    timed(test_one=2.0)
    assert "Test time 2 s" in run().stdout
    today = next((state / "test-audit").glob("*.json"))
    today.rename(today.with_name("2020-01-06.json"))                    # that was the last audit
    timed(test_one=7.0, test_near=4.96)                                 # 4.96 s is not "5 s or more"
    land({"tests/test_b.py": f"def test_two():\n{BODY}", "tests/test_empty.py": "x = 1\n"})
    second = run().stdout
    for part in ("Test time 12 s (last audit 2 s, +500%). 1 tests take 5 s", "New since 2020-01-06", "zero-test tests/test_empty.py",
                 "7.0 s (was 2.0 s) tests/test_a.py::test_one", "tests/test_a.py::test_one = tests/test_b.py::test_two"):
        assert part in second, second
    assert "# Test suite audit" in (state / "test-audit" / "report.md").read_text()
    assert git("worktree", "list").count("\n") == 1 and git("status", "--porcelain") == "", "nothing is left behind"

    # A week without timings: it says so, and keeps the old ones to compare with.
    today = max((state / "test-audit").glob("*.json"))
    (state / "post-landing" / "timings.xml").write_text("<cut off")
    assert "cannot be read" in run().stdout
    assert json.loads(today.read_text())["time"]["total"] == 2.0
    os.utime(state / "post-landing" / "timings.xml", (0, 0))
    timed(test_one=7.0)
    os.utime(state / "post-landing" / "timings.xml", (0, 0))
    assert "days old" in run().stdout

    git("remote", "set-url", "origin", str(tmp_path / "gone"))
    broken = run()
    assert broken.returncode == 1 and "could not run" in broken.stdout, "a job that cannot audit is not a quiet week"


def test_the_recorded_time_is_the_tests_own(tmp_path):
    """Known-bad case: by default junit bills the clean-up of the whole run to the last test."""
    for d in ("ops/scripts/quality", "tests", "docs/evidence"):
        (tmp_path / d).mkdir(parents=True)
    script = tmp_path / "ops" / "scripts" / "quality" / "full-suite-evidence.sh"
    script.write_text((SCRIPT.parent / script.name).read_text())
    (tmp_path / "tests" / "test_x.py").write_text(
        "import os, time\nimport pytest\n\n@pytest.fixture(scope='session')\ndef big():\n    yield\n    time.sleep(0.6)\n\n"
        "def test_last(big):\n    assert 'FULL_SUITE_JUNIT' not in os.environ\n")
    junit = tmp_path / "a b.xml"
    done = subprocess.run(["bash", str(script), str(tmp_path / "out.txt")], capture_output=True, text=True, timeout=100,
                          env=dict(os.environ, FULL_SUITE_JUNIT=str(junit), PATH=os.pathsep.join(
                              [str(Path(sys.executable).parent), os.environ["PATH"]])))
    assert done.returncode == 0, done.stdout + done.stderr
    case = next(ET.parse(junit).getroot().iter("testcase"))
    assert float(case.get("time")) < 0.5, case.attrib


def test_the_job_is_scheduled_and_deployed():
    manifest = (REPO / "ops" / "install" / "cron-manifest.yaml").read_text()
    block = manifest.split("- name: orch-weekly-test-audit\n", 1)[1].split("\n- name: ", 1)[0]
    for line in ("scope: orchestrator", "script: quality/orch-weekly-test-audit.py", "no_agent: true",
                 "deliver: telegram:"):
        assert line in block
    assert 'register_orch "ops/scripts/quality/orch-weekly-test-audit.py"' in \
        (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
