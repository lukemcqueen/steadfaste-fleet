"""Every harness registered with the fleet is an agent to the commit-scope guard."""
import re
import sys
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops" / "scripts" / "pre-commit-score"
REGISTRY = REPO / "ops" / "install" / "harnesses" / "registry.yaml"


def _entries():
    """(name, process names) for each harness integration entry."""
    text = REGISTRY.read_text()
    blocks = re.split(r"(?m)^  - name: ", text)[1:]
    seen = {}
    for block in blocks:
        name = block.split("\n", 1)[0].strip()
        match = re.search(r"(?m)^    process: \[(.*)\]", block)
        seen.setdefault(name, [p.strip() for p in match.group(1).split(",")] if match else [])
    return seen


def _classify(hook, chain):
    source = hook.read_text()
    start = source.index("_ANCESTRY_LOGIN_RE=")
    end = source.index("_commit_scope_guard() {")
    script = source[start:end] + '_commit_scope_classify "$1"\n'
    copy = hook.parent / "_probe.sh"
    copy.write_text(script)
    try:
        return subprocess.run(["bash", str(copy), chain], capture_output=True,
                              text=True, check=True).stdout.strip()
    finally:
        copy.unlink()


def _tree(tmp_path, registry=True):
    (tmp_path / "scripts").mkdir()
    shutil.copy(HOOK, tmp_path / "scripts" / "pre-commit-score")
    if registry:
        (tmp_path / "harnesses").mkdir()
        shutil.copy(REGISTRY, tmp_path / "harnesses" / "registry.yaml")
    return tmp_path / "scripts" / "pre-commit-score"


def test_every_registered_harness_declares_a_process():
    missing = [name for name, procs in _entries().items() if not procs]
    assert not missing, f"registry entries without `process:`: {missing}"


def test_every_registered_process_reads_as_an_agent(tmp_path):
    hook = _tree(tmp_path)  # the deployed layout
    for name, procs in _entries().items():
        for proc in procs:
            assert _classify(hook, f"bash /opt/x/{proc} -zsh /usr/bin/login") == "agent", name
    assert _classify(hook, "bash -zsh /usr/bin/login") == "human"
    assert _classify(hook, "bash pip -zsh /usr/bin/login") == "human"  # whole names only


def test_a_newly_registered_harness_needs_no_hook_change(tmp_path):
    hook = _tree(tmp_path)
    with (tmp_path / "harnesses" / "registry.yaml").open("a") as fh:
        fh.write("\n  - name: brand-new\n    process: [brandnew]\n")
    assert _classify(hook, "bash brandnew /usr/bin/login") == "agent"


def test_no_registry_fails_closed(tmp_path):
    assert _classify(_tree(tmp_path, registry=False), "bash -zsh /usr/bin/login") == "agent"


def test_an_interpreter_is_named_by_its_script():
    source = HOOK.read_text()
    start = source.index("_commit_scope_script_name() {")
    end = source.index("_commit_scope_actor() {")
    for args, want in (("node /a/node_modules/.bin/pi --resume x", "pi"),
                       ("node --no-warnings /a/bin/codex.js", "codex"),
                       ("python3 -m hermes_cli.main gateway run", "hermes_cli"),
                       ("node --require ./x.js /a/bin/pi", "pi"),
                       ("python3 -X dev -W ignore -m hermes_cli", "hermes_cli")):
        got = subprocess.run(["bash", "-c", source[start:end] + '_commit_scope_script_name "$1"',
                              "x", args], capture_output=True, text=True).stdout.strip()
        assert got == want, args


def test_the_real_process_walk_finds_a_registered_name(tmp_path):
    """A live parent chain, by executable name and by interpreter + script."""
    source = HOOK.read_text()
    walk = tmp_path / "walk.sh"
    walk.write_text(source[source.index("_ANCESTRY_LOGIN_RE="):source.index("_commit_scope_guard() {")]
                    + '_ANCESTRY_AGENT_NAMES=zzagent\n_commit_scope_actor\n')
    named = tmp_path / "zzagent"
    named.symlink_to(shutil.which("bash"))
    by_name = subprocess.run([str(named), "-c", f"bash {walk}; true"],
                             capture_output=True, text=True).stdout.strip()
    script = tmp_path / "zzagent.py"
    script.write_text(f"import subprocess\nsubprocess.run(['bash', {str(walk)!r}])\n")
    by_script = subprocess.run([sys.executable, str(script)],
                               capture_output=True, text=True).stdout.strip()
    assert (by_name, by_script) == ("agent", "agent")


def _author_refused(chain, author, agent="titus"):
    source = HOOK.read_text()
    start = source.index("_ANCESTRY_LOGIN_RE=")
    end = source.index("_commit_scope_guard() {")
    script = "_ANCESTRY_AGENT_NAMES=claude\n" + source[start:end].replace(
        '_ANCESTRY_AGENT_NAMES=""', "") + '_commit_author_refused "$1" "$2" "$3"\n'
    return subprocess.run(["bash", "-c", script, "x", chain, author, agent]).returncode == 0


def test_an_agent_may_not_commit_under_a_persons_name():
    agent, person = "bash /bin/claude -zsh /usr/bin/login", "bash -zsh /usr/bin/login"
    assert _author_refused(agent, "Pat Example")
    assert not _author_refused(agent, "titus-agent")
    assert not _author_refused(agent, "titusclaude")
    assert not _author_refused(person, "Pat Example")
    assert not _author_refused("bash cron", "Pat Example")  # no agent seen: not this check's call


def test_the_hook_runs_the_author_check_on_the_commit_being_made():
    assert '_commit_author_refused "$(_commit_scope_chain)" "$_AUTHOR_NAME" "$AGENT_NAME"' in HOOK.read_text()
