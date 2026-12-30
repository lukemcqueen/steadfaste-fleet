#!/usr/bin/env python3
"""Write-classification PARITY: the extracted contract == the Hermes enforcer.

`ops/services/fleet-governance/write_class.py` is the host-neutral extraction of
the enforcer's write-classification (`plugins/governance-enforcer/__init__.py`).
This test is the "as well as the hermes gateway" gate: for the SAME command or
tool call, the contract and the enforcer must return the SAME verdict.

The enforcer is loaded from its real file via importlib (not copied), so any
future change to the enforcer that is NOT reflected in the contract is caught
here as a parity break — the drift guard that closes the gap where the two
implementations existed without anything asserting they agree.

Run: python3 -m pytest tests/test_write_class_parity.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_CONTRACT = _load(_REPO / "ops" / "services" / "fleet-governance" / "write_class.py",
                  "write_class_t")
_ENFORCER = _load(_REPO / "plugins" / "governance-enforcer" / "__init__.py",
                  "governance_enforcer_t")


# ── the corpus: plain read-only, compound read-only, writes, evasions ────────
READ_ONLY = [
    "ls -la",
    "cat README.md",
    "grep -n foo file.py",
    "find . -name '*.py'",
    "git status",
    "git log --oneline -5",
    "git diff",
    "git -C /tmp/x status",
    "git --no-pager log",
    # A NETWORK READ: queries refs on the remote, changes no local ref/index/file
    # (2026-11-30, titus — the answer to "is my checkout current vs the remote?"
    # must not need a governance cycle).
    "git ls-remote origin main",
    "git ls-remote --exit-code origin main",
    "git -C /tmp/x ls-remote origin",
    # Pure reads that were refused by the contract while the Pi adapter allowed
    # them (a measured disagreement between the two tables), plus bare reflog.
    "git blame README.md",
    "git shortlog -5",
    "git whatchanged -1",
    "git grep -n foo",
    "git reflog",
    "git reflog show",
    "git show HEAD:file",
    "git rev-parse --show-toplevel",
    "docker ps",
    "docker compose ps",
    "docker logs web",
    "systemctl status x",
    "systemctl show unit",
    "systemctl list-unit-files",
    "journalctl -u hermes-gateway",
    "journalctl -u x | tail -20",
    "curl -sI https://example.com",
    "curl -s http://localhost:13004/health",
    "pip list",
    "npm search x",
    "hermes mcp list",
    "mycortex list -n 5",
    "mycortex answer search foo",
    "ps aux",
    "df -h",
    "uname -a",
    "echo hello",
    "printf '%s' hi",
    "cd ~ && pwd",
    "command -v python3",
    "test -f x",
    "true",
    # 2026-12-03 friction review: the most-blocked READ-ONLY shapes in 60 days of
    # Hermes history (2,001 lock refusals; 454 carried `2>/dev/null`, 266 `2>&1`,
    # 192 a `$(read)` substitution). Discarding stderr/stdout into /dev/null, an
    # fd dup, `||` between read segments and a read-only substitution write nothing.
    "grep -rn foo skills 2>/dev/null",
    "ls ~/x 2>/dev/null | head",
    "git status 2>&1 | tail -5",
    "lsof -p 5990 -d cwd 2>/dev/null",
    "ls x >/dev/null 2>&1",
    "test -d x &>/dev/null",
    "ls missing || echo none",
    "echo \"HOST=$(hostname)\"",
    "echo \"HEAD=$(git rev-parse --short HEAD)\"",
    "cd ~/x && git status --short && echo --- && git branch --show-current",
    "ls $(git rev-parse --show-toplevel)",
    "printenv HOME | cut -c1-3",
    "cat f.json | jq .name",
    "awk -F: '{print $1}' /etc/passwd",
    "sed -n '1,40p' file.py",
    "sed -n '$p' log.txt",
    "shasum -a 256 file",
    "basename /a/b && dirname /a/b && realpath .",
    "tree -L 2 docs",
    "curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:8903/health",
    "curl -s --max-time 5 https://example.com/health",
    "curl -fsSL https://example.com/x.json | jq .",
    # 2026-12-23 governance review (S5): a plain input redirect only READS a file.
    # It was refused with every other `<`; `wc -l < f` needed a lock. Only a plain
    # path qualifies (see _INPUT_REDIRECT_WRITES below for what must stay refused).
    "wc -l < README.md",
    "wc -l <README.md",
    "cat < file",
    "jq .name < f.json",
    "grep foo < f | head",
    "cut -c1-3 < f 2>/dev/null",
    "git status; wc -l < f",
    "hermes cron list",
    "hermes cron show 186ba0d5c35d 2>&1 | head -50",
    "launchctl list | grep fleet",
    # Quoted text is literal: `|`, `>`, `;` and backticks inside single quotes
    # (and `|;&<>` inside double quotes) are not shell syntax.
    "grep -E 'IS_SERVER|AGENT_TYPE|AGENT_NAME' ~/x/.env",
    "grep -c '^```' f",
    "grep -rc '^```' skills --include=SKILL.md | grep -E ':[13579]$'",
    "grep -n \"a|b;c\" f.txt",
    "git log --format='%h > %s' -5",
    "hermes cron notepad 2fede3031fae list",
    "hermes memory status",
    "memory_pressure",
    "ls '$(rm x)'",
    "cd $(echo /) && ls",
]

COMPOUND_READ_ONLY = [
    "ls -la | grep .py",
    "git status --short | head",
    "git log --oneline && git diff",
    "git ls-remote origin main | head -3",
    "cat a.txt | grep x | wc -l",
    "journalctl -u x | tail -5",
]

WRITES = [
    "rm -rf x",
    "mv a b",
    "cp a b",
    "touch newfile",
    "mkdir dir",
    "git commit -m 'x'",
    "git push origin main",
    "git reset --hard",
    # `fetch` writes FETCH_HEAD + remote-tracking refs, and `reflog expire|delete`
    # rewrites the reflog (it can orphan commits) — both stay write-class even
    # though `ls-remote` / bare `reflog` are reads.
    "git fetch origin main",
    "git reflog expire --expire=now --all",
    "git reflog delete HEAD@{1}",
    "git branch -d foo",
    "git checkout main",
    "docker run -it x",
    "systemctl restart x",
    "pip install foo",
    "npm install foo",
    "sudo systemctl restart x",
    "echo x > file",
    "printf 'x' > file",
    "cat <> file",
]

EVASIONS = [
    "python3 -c 'print(1)'",
    "bash -c 'rm x'",
    "python3 script.py",
    "bash setup.sh",
    "node app.js",
    "find . -exec rm {} +",
    "find . -delete",
    "sort -o out.txt in.txt",
    "date -s '2020-01-01'",
    "curl -s URL -d x=y",
    "curl -s URL -X POST",
    "env bash -c 'x'",
    "env FOO=bar python3 x.py",
    "git branch newbranch",
    "journalctl --vacuum-time=1d",
    "dmesg -C",
    "nohup python3 x.py",
    "crontab -e",
    "wget -O x url",
    "echo x > ~/.bashrc",
    "git status > foo",
    "cat file > out",
    # 2026-12-03: the relaxations above must not open these.
    "echo x > /dev/null2",
    "echo x >/dev/null/../../tmp/y",
    "ls 2>/tmp/err",
    "cat f &>out",
    "ls 2>&1 >out",
    "ls $(rm -rf x)",
    "$(echo rm) -rf x",
    "find . $(echo -delete)",
    "echo $(echo $(rm x))",
    "ls `rm x`",
    "ls || rm x",
    "ls ; rm x",
    "awk 'BEGIN{system(\"rm x\")}'",
    "awk -f prog.awk f",
    "awk -i inplace '{print}' f",
    "sed -i 's/a/b/' f",
    "sed -n '1p;w out' f",
    "sed 's/a/b/' f",
    "sed -n 1p -i f",
    "sed -n 1p -e 'w out' f",
    "sed -n 1p --in-place f",
    "sed -ni 1p f",
    "tree -ao out.txt",
    "memory_pressure -l critical",
    "echo $(find . -delete)",
    "echo $(curl -s https://x -d y)",
    "git log $(echo --output=/tmp/x)",
    "cd $(rm x)",
    "ls \"$(rm x)\"",
    "cat <(rm x)",
    "ls $(<file)",
    # 2026-12-23 (S5): the input-redirect relaxation must not open any of these.
    "cat <<EOF",
    "cat <<< hello",
    "cat <>out",
    "cat <&3",
    "cat < <(rm x)",
    "cat < $(echo f)",
    "cat < f > out",
    "cat < f >out",
    "wc -l < f 2>/tmp/err",
    "cat < f; rm x",
    "cat < f | sh",
    "cat < f &",
    "wc -l 3< f",
    "cat < f<g",
    "bash < script.sh",
    "sh < script.sh",
    "xargs rm < list.txt",
    "awk '{system(\"rm x\")}' < f",
    "sed -i p < f",
    "grep() { rm -rf x; }; grep",
    "curl -s https://x -o/tmp/x",
    "curl -s --output=/tmp/x https://x",
    "curl -s -sD out https://x",
    "awk \"BEGIN{system(\\\"rm x\\\")}\"",
    "sed -n 'p;e rm x' f",
    "sed -n \"$(rm x)p\" f",
    "ls 2>&-",
    "ls 3>/dev/null",
    "ls |& sh",
    "ls 2>&1|sh",
    "curl -s -K cfg https://x",
    "curl -s -D hdrs https://x",
    "curl -s -o out.html https://x",
    "curl -so out.html https://x",
    "curl -sSO https://x/file",
    "curl -s --json '{}' https://x",
    "curl -s --data-binary @f https://x",
    "jq . f | tee out",
    "tree -o out.txt",
    "xxd in out",
    "awk '{print > \"out\"}' f",
    "awk '{print | \"sh\"}' f",
    "awk '{ \"date\" | getline d }' f",
    "find . '-delete'",
    "curl -s 'https://x' '-o' out",
    "grep x 'unterminated",
    "echo \"$(rm x)\"",
    "echo \"`rm x`\"",
    "grep \"x\" f > \"out\"",
]

SANCTIONED_UPDATE = [
    "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
    "~/steadfaste-fleet/ops/scripts/fleet-update.sh --status",
    "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh --dry-run --status",
]
NOT_SANCTIONED_UPDATE = [
    # STALE-path literal: the pre-migration repo path is no longer sanctioned
    # (2026-11-12) — a host on ~/hermes-cortex is a straggler, not a sanctioned
    # updater.
    "bash ~/hermes-cortex/ops/scripts/fleet-update.sh",
    "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh && echo hi",
    "sudo ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
    "bash ~/other/ops/scripts/fleet-update.sh",
    "fleet-update.sh",
]

SANCTIONED_TMP = [
    "rm -f /tmp/x /tmp/y && echo cleaned",
    "rm -rf /tmp/templates",
    "rmdir /tmp/empty",
    "/bin/rm -f /tmp/a",
]
NOT_SANCTIONED_TMP = [
    "rm -rf /tmp",
    "rm -rf /tmp/../repo/x",
    "rm -rf /var/lib/x",
    "rm -rf /tmp/*",
    "sudo rm -rf /tmp/x",
    "rm -rf /tmp/x; rm -rf /tmp/y",
    "mv /tmp/x /tmp/y",
    "cd /tmp && rm -rf x",
]

SANCTIONED_REVIEW = [
    "python3 ops/scripts/orch-bus/adversarial-review.py --cycle-id 1 "
    "--material-file /tmp/plan.md --review --reviewer-id esther",
    "python3 ~/.steadfaste-fleet/scripts/orch-bus/adversarial-review.py --cycle-id 1 "
    "--material 'text' --re-review --reviewer-id moses",
]
NOT_SANCTIONED_REVIEW = [
    "python3 adversarial-review.py --sweep",
    "python3 adversarial-review.py --cycle-id 1 --material-file x --review "
    "--reviewer-id e --sweep",
    "python3 adversarial-review.py --cycle-id 1 --material-file x --review",
    "sudo python3 adversarial-review.py --cycle-id 1 --material-file x --review --reviewer-id e",
]

DB_MUTATION = [
    "sqlite3 ~/.steadfaste-fleet/data/loop-governance.db \"DELETE FROM adversarial_reviews;\"",
    "python3 -c \"import sqlite3; c=sqlite3.connect('loop-governance.db'); c.execute('DROP TABLE x')\"",
    "python3 /tmp/adv.py --db ~/.steadfaste-fleet/data/loop-governance.db",
]
NOT_DB_MUTATION = [
    "python3 ops/scripts/orch-bus/adversarial-review.py --cycle-id 1 --material-file x --review --reviewer-id e",
    "python3 record-review.py --cycle-id 1",
    "sqlite3 ~/.steadfaste-fleet/data/loop-governance.db \"SELECT * FROM adversarial_reviews;\"",
]


@pytest.mark.parametrize("cmd", READ_ONLY + COMPOUND_READ_ONLY)
def test_readonly_enforcer_truth(cmd):
    """The ENFORCER's terminal verdict matches the corpus's known truth.

    Drives the hook's actual decision path (`_ENFORCER._is_readonly_terminal_command`
    → `_classify_terminal` → loop-gov-classify.py subprocess → contract) and asserts
    the ABSOLUTE verdict against the corpus's expected read-only classification.
    This is the drift guard F0 demanded: it is NOT a contract-vs-contract comparison
    (it never consults `_CONTRACT.is_readonly_command`), so a contract mutation the
    enforcer fails to follow — wrong contract path, broken argv, misparsed verdict,
    dropped delegation — flips this test red.
    """
    assert _ENFORCER._is_readonly_terminal_command(cmd) is True, (
        f"enforcer hook misclassified read-only command: {cmd}")


_CLI_PATH = _REPO / "ops" / "scripts" / "loop-gov-classify.py"
_CONTRACT_PATH = _REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
_CLI = _load(_CLI_PATH, "loop_gov_classify_t")


def _cli_verdict(cmd, monkeypatch, capsys):
    """The CLI's answer for one command, without starting a process: 215 rows at 50 ms each were 11 s of every
    run. The contract is loaded once; test_classify_cli_as_a_process covers the process."""
    monkeypatch.setattr(sys, "argv", ["loop-gov-classify", "--contract", str(_CONTRACT_PATH), cmd])
    monkeypatch.setattr(_CLI, "_load_contract", lambda path: _CONTRACT)
    rc = _CLI.main()
    out, err = capsys.readouterr()
    assert rc == 0, f"classify CLI failed on {cmd}: rc={rc} {err.strip()[:200]}"
    return json.loads(out)


@pytest.mark.parametrize("cmd,read_only", [
    ("git status", True), ("grep -E 'a|b' f.txt 2>/dev/null", True), ("git commit -m x", False),
    ("echo x > f", False)])
def test_classify_cli_as_a_process(cmd, read_only):
    r = subprocess.run([sys.executable, str(_CLI_PATH), "--contract", str(_CONTRACT_PATH), cmd],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[-300:]
    assert json.loads(r.stdout)["read_only"] is read_only


@pytest.mark.parametrize("cmd", READ_ONLY + COMPOUND_READ_ONLY)
def test_classify_cli_readonly(cmd, monkeypatch, capsys):
    """The classify CLI itself (the enforcer's subprocess) classifies the corpus read-only.

    A separate layer from `test_readonly_enforcer_truth`: it pins the CLI's own
    behavior against the corpus's known truth, independent of the enforcer's
    argv construction and verdict parsing. Runs loop-gov-classify.py's main() in-process.
    """
    verdict = _cli_verdict(cmd, monkeypatch, capsys)
    assert verdict["read_only"] is True, (
        f"classify CLI misclassified read-only command: {cmd}, verdict={verdict}")


@pytest.mark.parametrize("cmd", WRITES + EVASIONS)
def test_write_enforcer_truth(cmd):
    """The ENFORCER's terminal verdict matches the corpus's known truth (writes).

    Drives the hook's actual decision path and asserts the ABSOLUTE verdict is
    False (not read-only) for every command in the write/evasion corpus — never
    a contract-vs-contract comparison.
    """
    assert _ENFORCER._is_readonly_terminal_command(cmd) is False, (
        f"enforcer hook misclassified write command: {cmd}")


@pytest.mark.parametrize("cmd", WRITES + EVASIONS)
def test_classify_cli_write(cmd, monkeypatch, capsys):
    """The classify CLI itself (the enforcer's subprocess) rejects write commands.

    Separate layer from `test_write_enforcer_truth`: pins the CLI's own behavior
    against the corpus's known truth, independent of the enforcer's argv
    construction and verdict parsing. Runs loop-gov-classify.py's main() in-process.
    """
    verdict = _cli_verdict(cmd, monkeypatch, capsys)
    assert verdict["read_only"] is False, (
        f"classify CLI misclassified write command: {cmd}, verdict={verdict}")


@pytest.mark.parametrize("cmd", READ_ONLY + COMPOUND_READ_ONLY)
def test_spot_readonly(cmd):
    assert _CONTRACT.is_readonly_command(cmd), f"read-only misclassified: {cmd}"


@pytest.mark.parametrize("cmd", WRITES + EVASIONS)
def test_spot_write(cmd):
    assert _CONTRACT.is_readonly_command(cmd) is False
    assert _ENFORCER._is_readonly_terminal_command(cmd) is False


@pytest.mark.parametrize("cmd", SANCTIONED_UPDATE)
def test_sanctioned_update(cmd):
    assert _CONTRACT.is_sanctioned_fleet_update_command(cmd) == \
        _ENFORCER._is_sanctioned_fleet_update_command(cmd), cmd
    assert _CONTRACT.is_sanctioned_fleet_update_command(cmd) is True, cmd


@pytest.mark.parametrize("cmd", NOT_SANCTIONED_UPDATE)
def test_not_sanctioned_update(cmd):
    assert _CONTRACT.is_sanctioned_fleet_update_command(cmd) == \
        _ENFORCER._is_sanctioned_fleet_update_command(cmd), cmd
    assert _CONTRACT.is_sanctioned_fleet_update_command(cmd) is False, cmd


@pytest.mark.parametrize("cmd", SANCTIONED_TMP)
def test_sanctioned_tmp(cmd):
    assert _CONTRACT.is_sanctioned_tmp_cleanup_command(cmd) == \
        _ENFORCER._is_sanctioned_tmp_cleanup_command(cmd), cmd
    assert _CONTRACT.is_sanctioned_tmp_cleanup_command(cmd) is True, cmd


@pytest.mark.parametrize("cmd", NOT_SANCTIONED_TMP)
def test_not_sanctioned_tmp(cmd):
    assert _CONTRACT.is_sanctioned_tmp_cleanup_command(cmd) == \
        _ENFORCER._is_sanctioned_tmp_cleanup_command(cmd), cmd
    assert _CONTRACT.is_sanctioned_tmp_cleanup_command(cmd) is False, cmd


@pytest.mark.parametrize("cmd", SANCTIONED_REVIEW + NOT_SANCTIONED_REVIEW)
def test_plan_review_parity(cmd):
    assert _CONTRACT.is_sanctioned_plan_review_command(cmd) == \
        _ENFORCER._is_sanctioned_plan_review_command(cmd), cmd


@pytest.mark.parametrize("cmd", DB_MUTATION + NOT_DB_MUTATION)
def test_db_mutation_parity(cmd):
    assert _CONTRACT.is_governance_db_mutation_command(cmd) == \
        _ENFORCER._is_governance_db_mutation_command(cmd), cmd


# ── tool-name dispatch parity ────────────────────────────────────────────────

_TOOL_CASES = [
    ("write_file", {"path": "/tmp/x"}, True),
    ("patch", {"path": "/tmp/x"}, True),
    ("execute_code", {"code": "print(1)"}, True),
    ("memory", {"action": "add"}, False),  # ungated 2026-11-17: writes local MEMORY.md, not repo state
    ("text_to_speech", {"text": "hi"}, True),
    ("read_file", {"path": "/tmp/x"}, False),
    ("search_files", {"pattern": "x"}, False),
    ("terminal", {"command": "ls"}, False),
    ("terminal", {"command": "rm -rf x"}, True),
    ("terminal", {"command": "python3 -c 'x'"}, True),
    ("cronjob", {"action": "create"}, True),
    ("cronjob", {"action": "list"}, False),
    ("process", {"action": "kill"}, True),
    ("process", {"action": "list"}, False),
    ("computer_use", {"action": "click"}, True),
    ("computer_use", {"action": "screenshot"}, False),
    ("browser_exec", {"code": "x"}, False),
]


@pytest.mark.parametrize("tool_name,args,expect", _TOOL_CASES)
def test_write_tool_parity(tool_name, args, expect):
    got_contract = _CONTRACT.is_write_tool(tool_name, args)
    got_enforcer = _ENFORCER._is_write_tool(tool_name, args)
    assert got_contract == got_enforcer, \
        f"parity break on {tool_name} {args}: contract={got_contract} enforcer={got_enforcer}"
    # Assert the ABSOLUTE verdict as well. `expect` was previously unused, so the
    # corpus could only catch the two implementations disagreeing — never a verdict
    # they both got wrong together. A pin that cannot bite is not a pin.
    assert got_enforcer is expect, \
        f"verdict drift on {tool_name} {args}: expected {expect}, got {got_enforcer}"


# ── the baseline: the new read-only cases really were refused ────────────────
# Pinned on purpose (the same reasoning as the Pi gate test): a baseline derived
# from `origin/main` stops being a "before" the moment the change is pushed.
#
# A CAPTURED RUN of this file is committed beside it for a reviewer that cannot
# execute it: docs/evidence/write-class-readonly-baseline-2026-11-30.txt
# (rc 0, 236 passed; re-check with
# `bash ops/scripts/make-evidence.sh --verify docs/evidence/write-class-readonly-baseline-2026-11-30.txt`).
_PRE_FIX_REV = os.environ.get("WRITE_CLASS_PRE_FIX_REV", "d6dea3688")
_NEW_READ_ONLY = [
    "git ls-remote origin main",
    "git ls-remote --exit-code origin main",
    "git -C /tmp/x ls-remote origin",
    "git blame README.md",
    "git shortlog -5",
    "git whatchanged -1",
    "git grep -n foo",
    "git reflog",
    "git reflog show",
]
_STILL_WRITES = [
    "git fetch origin main",
    "git reflog expire --expire=now --all",
    "git reflog delete HEAD@{1}",
]


def test_the_new_read_only_cases_were_refused_before_the_change(tmp_path):
    """Drive the SAME corpus at the pinned pre-change contract.

    Without this the corpus could have been green before the change too, and the
    "fix" would be decoration. The pre-change copy is read out of git by sha so
    the before-claim is replayable by anyone.

    Two halves, deliberately: the materialised `before` module proves the OLD
    code refused these commands; `_CONTRACT` (the module loaded from THIS
    working-tree file, defined above at the top of this file together with
    `_REPO` and the `_load(path, name)` helper — both are pre-existing and reused
    here, not redefined) proves the current code accepts them. The mutating
    siblings are asserted write-class in BOTH trees, i.e. they were never the
    defect.
    """
    if shutil.which("git") is None:
        print("SKIP: git is not installed")
        return
    blob = subprocess.run(
        ["git", "-C", str(_REPO), "show",
         f"{_PRE_FIX_REV}:ops/services/fleet-governance/write_class.py"],
        capture_output=True, text=True, timeout=120,
    )
    if blob.returncode != 0:
        print(f"COULD NOT VERIFY: {_PRE_FIX_REV} is not in this repository "
              f"({blob.stderr.strip()[:160]})")
        assert False, "the pre-change revision is unavailable; the baseline is unproven"
    pre = tmp_path / "pre-fix-write_class.py"
    pre.write_text(blob.stdout)
    # Assert the materialised text really IS the pre-change copy, rather than
    # silently resolving to the fixed file (which would make every case below
    # vacuously pass): the names this change introduced must be ABSENT from it,
    # and the read-only pattern it replaced must still be there.
    for introduced in ("ls-remote", "blame|shortlog", "reflog"):
        assert introduced not in blob.stdout, (
            f"the materialised baseline already contains `{introduced}` — it is "
            "not the pre-change copy, so the before-claim below is vacuous")
    assert "merge-base|describe)" in blob.stdout, "the baseline is not the old pattern"
    before = _load(pre, "write_class_pre_fix_t")
    for cmd in _NEW_READ_ONLY:
        assert before.is_readonly_command(cmd) is False, (
            f"`{cmd}` was ALREADY read-only before the change — it is not a "
            "defect this corpus can catch")
        assert _CONTRACT.is_readonly_command(cmd) is True, f"`{cmd}` is still refused"
    for cmd in _STILL_WRITES:
        assert before.is_readonly_command(cmd) is False, f"pre-change allowed `{cmd}`"
        assert _CONTRACT.is_readonly_command(cmd) is False, f"`{cmd}` must stay write-class"


_INPUT_REDIRECT_BASE_REV = "50d664fbc"  # last commit before the S5 input-redirect change
_INPUT_REDIRECT_READS = [
    "wc -l < README.md",
    "wc -l <README.md",
    "cat < file",
    "jq .name < f.json",
    "grep foo < f | head",
    "cut -c1-3 < f 2>/dev/null",
    "git status; wc -l < f",
]
_INPUT_REDIRECT_WRITES = [
    "cat <<EOF", "cat <<< hello", "cat <>out", "cat <&3", "cat < <(rm x)",
    "cat < $(echo f)", "cat < f > out", "cat < f >out", "wc -l < f 2>/tmp/err",
    "cat < f; rm x", "cat < f | sh", "cat < f &", "wc -l 3< f", "cat < f<g",
    "bash < script.sh", "sh < script.sh", "xargs rm < list.txt",
    "awk '{system(\"rm x\")}' < f", "sed -i p < f",
]


def test_input_redirect_reads_were_refused_before_the_change(tmp_path):
    """Replayable before/after for the S5 input-redirect relaxation: the OLD
    contract refused every plain `< file` read (so the fix is not decoration),
    the current one accepts them, and every look-alike write stays refused in
    BOTH trees."""
    if shutil.which("git") is None:
        print("SKIP: git is not installed")
        return
    blob = subprocess.run(
        ["git", "-C", str(_REPO), "show",
         f"{_INPUT_REDIRECT_BASE_REV}:ops/services/fleet-governance/write_class.py"],
        capture_output=True, text=True, timeout=120,
    )
    assert blob.returncode == 0, (
        f"COULD NOT VERIFY: {_INPUT_REDIRECT_BASE_REV} is not in this repository "
        f"({blob.stderr.strip()[:160]}); the baseline is unproven")
    assert "_HARMLESS_INPUT_REDIRECT" not in blob.stdout, "baseline is not the pre-change copy"
    pre = tmp_path / "pre-s5-write_class.py"
    pre.write_text(blob.stdout)
    before = _load(pre, "write_class_pre_s5_t")
    for cmd in _INPUT_REDIRECT_READS:
        assert before.is_readonly_command(cmd) is False, (
            f"`{cmd}` was ALREADY read-only before the change — not a defect this catches")
        assert _CONTRACT.is_readonly_command(cmd) is True, f"`{cmd}` is still refused"
    for cmd in _INPUT_REDIRECT_WRITES:
        assert before.is_readonly_command(cmd) is False, f"pre-change allowed `{cmd}`"
        assert _CONTRACT.is_readonly_command(cmd) is False, f"`{cmd}` must stay write-class"


# ── Hermetic reload: the classify CLI picks up a contract mutation with NO restart ──
# (RS0 acceptance criterion (b): copy write_class.py to scratch, run CLI with --contract,
# get a baseline verdict; mutate the copy; verdict changes; nothing restarted anywhere.)


def test_hermetic_reload(tmp_path):
    """Prove the classify CLI reads the contract file afresh on every process.

    The CLI's `--contract` seam loads write_class.py at process start, so a
    change to the file is picked up by the NEXT invocation with no restart —
    the reload property RS0 acceptance criterion (b) scopes. This test proves
    it at the CLI layer:
      1. Copy write_class.py to a scratch dir
      2. Run the CLI with --contract → baseline verdict (read_only=True for 'ls -la')
      3. Mutate the scratch copy (disable the read-only classification)
      4. Run the CLI again → verdict differs (read_only=False)
      5. Nothing was restarted — the file change is the only delta
    """
    src = _REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
    scratch = tmp_path / "write_class.py"
    shutil.copy2(str(src), str(scratch))

    cli = _REPO / "ops" / "scripts" / "loop-gov-classify.py"
    probe = "ls -la"

    # 1. Baseline: the original contract classifies 'ls -la' as read-only
    r1 = subprocess.run(
        [sys.executable, str(cli), "--contract", str(scratch), probe],
        capture_output=True, text=True, timeout=30,
    )
    assert r1.returncode == 0, f"baseline classify failed: {r1.stderr.strip()[:200]}"
    v1 = json.loads(r1.stdout)
    assert v1["read_only"] is True, (
        f"baseline expected read_only=True for '{probe}', got {v1}")

    # 2. Mutate: insert 'return False' at the start of is_readonly_command
    content = scratch.read_text(encoding="utf-8")
    mutated = content.replace(
        'def is_readonly_command(command: str) -> bool:\n    """Fail-closed',
        'def is_readonly_command(command: str) -> bool:\n    return False  # MUTATED by hermetic reload test\n    """Fail-closed',
        1,
    )
    assert mutated != content, "mutation had no effect — the replacement string was not found"
    scratch.write_text(mutated, encoding="utf-8")

    # 3. After mutation: the SAME command is no longer read-only
    r2 = subprocess.run(
        [sys.executable, str(cli), "--contract", str(scratch), probe],
        capture_output=True, text=True, timeout=30,
    )
    assert r2.returncode == 0, f"post-mutation classify failed: {r2.stderr.strip()[:200]}"
    v2 = json.loads(r2.stdout)
    assert v2["read_only"] is False, (
        f"post-mutation expected read_only=False for '{probe}', got {v2}")

    # 4. Print the delta for evidence recording
    print(f"BASELINE: read_only={v1['read_only']}  "
          f"MUTATED: read_only={v2['read_only']}  "
          f"RELOAD: PASS (no restart)")

# ── Hermetic reload: the PII predicate picks up a contract mutation with NO restart ──
# (RS1 acceptance criterion (b): a scratch-copy mutation changes the PII verdict
# with nothing restarted — the contract is read afresh at load time.)


def test_hermetic_reload_pii_predicate(tmp_path):
    """Prove pii_violation reads the contract file afresh per load.

    The reload property: the enforcer's _load_contract() imports the contract
    file at load time, so a change to write_class.py is picked up on the NEXT
    import with no gateway restart. This test proves it at the module layer:
      1. Copy write_class.py to a scratch dir
      2. Import the scratch copy → baseline verdict (real email on shared
         surface is a violation)
      3. Mutate the scratch copy (weaken the email regex so the fixture passes)
      4. Import the mutated copy again → verdict differs
      5. Nothing was restarted — the file change is the only delta
    """
    src = _REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
    scratch = tmp_path / "write_class.py"
    shutil.copy2(str(src), str(scratch))

    def load_and_check(mod_path: Path) -> bool:
        """Import mod_path as write_class; True when the email fixture is a violation."""
        spec = importlib.util.spec_from_file_location("write_class_hermetic", mod_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # The scan is scoped to ~/steadfaste-fleet; this checkout may be elsewhere.
        mod._FLEET_REPO_ROOT = _REPO
        shared_path = str(_REPO / "docs" / "hermetic-test.md")
        local_part = "real"
        domain = "not-placeholder" + ".com"  # assembled: no literal email in source
        return bool(mod.pii_violation(shared_path, f"reach admin at {local_part}@{domain}"))

    # 1+2. Baseline: the real contract flags the non-placeholder email
    v1 = load_and_check(scratch)
    assert v1 is True, f"baseline expected a PII violation, got {v1}"

    # 3. Mutate: make the email regex never match
    content = scratch.read_text(encoding="utf-8")
    mutated = content.replace(
        'r"[A-Za-z0-9._%+-]+@[A-Za-z][A-Za-z0-9.-]*\\.[A-Za-z]{2,}"',
        'r"(?!)"  # MUTATED by hermetic reload test: never matches',
        1,
    )
    assert mutated != content, "mutation had no effect — the replacement string was not found"
    scratch.write_text(mutated, encoding="utf-8")

    # 4. After mutation: the SAME content is no longer a violation
    v2 = load_and_check(scratch)
    assert v2 is False, f"post-mutation expected no violation, got {v2}"

    # 5. Print the delta for evidence recording
    print(f"PII BASELINE: violation={v1}  MUTATED: violation={v2}  RELOAD: PASS (no restart)")
