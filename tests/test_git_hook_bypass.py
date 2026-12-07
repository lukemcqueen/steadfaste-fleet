"""Vector table for ops/scripts/lib/git-hook-bypass.py (typed-command hook-skip guard).

The same BLOCK/ALLOW tables are run against the module and against both consumers (the Hermes
enforcer and the Claude Code PreToolUse hook — see test_no_verify_consumers.py), so the three
cannot drift. Plan: cycle 11598 (plan reviews ADV-11598-1..55); operator scope decision:
loop-governance event #455.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "ops" / "scripts" / "lib" / "git-hook-bypass.py"


def load_detector():
    spec = importlib.util.spec_from_file_location("git_hook_bypass", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DET = load_detector()

# alias table used for every vector: (repo_dir is ignored) name -> (rc, value)
ALIASES = {
    "ci": (0, "commit --no-verify"),
    "cm": (0, "commit -m"),
    "ship": (0, "!git push --no-verify"),
    "lg": (0, "log --oneline"),
}


def fake_lookup(repo_dir, name):
    return ALIASES.get(name, (1, ""))


def judge(cmd, cwd=None):
    return DET.find_bypass(cmd, cwd=cwd, alias_lookup=fake_lookup)


BLOCK = [
    # rule 1 — --no-verify and git's unambiguous long-option prefixes, any subcommand
    "git commit --no-verify -m x",
    "git commit -m x --no-verify",
    "git push --no-verify",
    "git push --no-verif origin main",
    "git commit --no-ver -m x",
    "git merge --no-verify feature",
    "git rebase --no-verify main",
    "git am --no-verify < p.patch",
    'git commit "--no-verify" -m x',
    "git commit $'--no-verify' -m x",
    "git commit \\--no-verify -m x",
    "git --no-verify commit -m x",
    # rule 2 — -n clusters on commit (and option-argument arity)
    "git commit -n -m x",
    "git commit -an -m x",
    "git commit -nm x",
    "git commit -anm x",
    "git commit -S -n -m x",
    "git commit -u -n -m x",
    "git commit -u --no-verify -m x",
    "git commit --gpg-sign --no-verify -m x",
    "git -C /tmp commit -n -m x",
    "git -c user.name=x commit -n -m x",
    # wrappers and program forms
    "env git commit -n -m x",
    "command git commit -n -m x",
    "timeout 30 git push --no-verify",
    "nice -n 5 git commit --no-verify -m x",
    "/usr/bin/git commit --no-verify -m x",
    "\"git\" commit --no-verify -m x",
    "nohup git push --no-verify &",
    "xargs -I{} git commit --no-verify -m {}",
    "find . -name x -exec git commit --no-verify -m x \\;",
    "git-commit --no-verify -m x",
    "$(git --exec-path)/git-commit --no-verify -m x",
    "$(command -v git) commit -n -m x",
    # separators, redirections, substitutions, nested shells, heredocs
    "cd /tmp && git commit --no-verify -m x",
    "true; git push --no-verify",
    "git status | cat; git commit -n -m x",
    "git commit -m x 2>&1 --no-verify",
    "git commit -m x >/dev/null --no-verify",
    "git commit -m x &>/dev/null --no-verify",
    "echo $(git commit --no-verify -m x)",
    "echo `git commit --no-verify -m x`",
    "bash -c 'git commit --no-verify -m x'",
    "sh -c \"git push --no-verify\"",
    "zsh -lc 'git commit -n -m x'",
    "eval 'git commit --no-verify -m x'",
    "bash <<EOF\ngit commit --no-verify -m x\nEOF",
    "bash -s <<'EOF'\ngit push --no-verify\nEOF",
    # rule 3 — expansion-built flags on hook-relevant subcommands
    "f=--no-verify; git commit $f -m x",
    "git commit ${X:---no-verify} -m x",
    "git commit --no-{verify,x} -m x",
    "git commit --no-$(echo verify) -m x",
    "git push \"$FLAGS\" origin main",
    # rule 4 — invocation config / git-dir
    "git -c core.hooksPath=/dev/null commit -m x",
    "git -c core.hookspath= commit -m x",
    "git -c CORE.HOOKSPATH=/tmp/h push",
    "git -c include.path=/tmp/evil.cfg commit -m x",
    "git -c includeIf.gitdir:/.path=/tmp/x commit -m x",
    "git -c alias.ci='commit --no-verify' ci -m x",
    "git -c alias.p='!git push --no-verify' p",
    "git --config-env=core.hooksPath=HP commit -m x",
    "git --config-env=alias.ci=V ci -m x",
    "git --git-dir=/tmp/other/.git commit -m x",
    "git --git-dir /tmp/other/.git commit -m x",
    "git clone -c core.hooksPath=/dev/null https://example.invalid/r.git /tmp/r",
    "git clone --config core.hooksPath=/dev/null https://example.invalid/r.git",
    "git init --config=core.hooksPath=/dev/null",
    # rule 5 — protected environment
    "GIT_CONFIG_GLOBAL=/dev/null git commit -m x",
    "GIT_CONFIG_SYSTEM=/dev/null git push",
    "GIT_DIR=/tmp/elsewhere git commit -m x",
    "GIT_COMMON_DIR=/tmp/c git commit -m x",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
    "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null; git commit -m x",
    "export GIT_CONFIG_GLOBAL=/dev/null",
    "declare -x GIT_DIR=/tmp/x",
    "GIT_CONFIG_PARAMETERS=\"'core.hookspath'='/dev/null'\" git commit -m x",
    "HOME=/tmp git commit -m x",
    "XDG_CONFIG_HOME=/tmp/x git push",
    "export HOME=/tmp/h",
    "export HOME=/tmp/h; git commit -m x",
    "unset HOME; git commit -m x",
    "unset HOME",
    "HOME=/tmp/h",
    "typeset -x XDG_CONFIG_HOME=/tmp/x",
    "set -a; HOME=/tmp/h",
    "HOME=/tmp bash -c 'git commit -m x'",
    "HOME=/tmp eval 'git commit -m x'",
    "env -i git commit -m x",
    "env -i PATH=/usr/bin git commit -m x",
    "env -u HOME git commit -m x",
    "env HOME=/tmp git commit -m x",
    "sudo git commit -m x",
    "sudo -u other git push",
    # rule 6 — persistent config writes
    "git config core.hooksPath /dev/null",
    "git config --local core.hooksPath /dev/null",
    "git config --global --unset core.hooksPath",
    "git config --global --unset-all core.hooksPath",
    "git config --global --replace-all core.hooksPath /tmp",
    "git config --remove-section core",
    "git config --global --rename-section core x",
    "git config --edit",
    "git config --global -e",
    "git config set core.hooksPath /dev/null",
    "git config unset --global core.hooksPath",
    "git config remove-section core",
    "git config include.path /tmp/evil",
    "git config --add includeIf.gitdir:~/.path /tmp/evil",
    "git config alias.ci 'commit --no-verify'",
    "git config alias.ci commit",
    "git config --global alias.p '!git push --no-verify'",
    # rule 7 — hook-free commit creation / ref moves
    "git commit-tree HEAD^{tree} -m x",
    "git send-pack origin main",
    "git fast-import < stream",
    "git mktag < tag.txt",
    "git update-ref refs/heads/main abc123",
    "git update-ref HEAD abc123",
    "git replace --graft HEAD HEAD~2",
    "git hash-object -t commit -w --stdin < c.txt",
    "git hash-object --type=commit -w x",
    "git stash create",
    "git stash store abc123",
    # diff review ADV-11598-56/57: quoting, grouping, stdin scripts, case, wrappers
    "g''it push --no-verify",
    '"g"it commit -n -m x',
    "g\\it push --no-verify",
    "{ git push --no-verify; }",
    "(git push --no-verify)",
    "! git push --no-verify",
    "if true; then git push --no-verify; fi",
    "for i in 1; do git commit -n -m x; done",
    "while false; do :; done; until true; do git push --no-verify; done",
    "echo 'git push --no-verify' | bash",
    "printf 'git commit -n -m x\\n' | sh",
    "bash <<< 'git push --no-verify'",
    "source <(echo 'git push --no-verify')",
    "bash <(echo 'git push --no-verify')",
    "eval \"$(printf 'git push --no-verify')\"",
    "bash -c \"$(echo git push --no-verify)\"",
    "GIT push --no-verify",
    "/usr/bin/Git commit -n -m x",
    "exec -a x git push --no-verify",
    "env -P /usr/bin git push --no-verify",
    "nice -n5 git commit -n -m x",
    "xcrun git push --no-verify",
    "arch -arm64 git push --no-verify",
    "setsid git push --no-verify",
    "watch -n 5 git push --no-verify",
    "su -c 'git push --no-verify' luke",
    "ssh host git push --no-verify",
    "someunknownwrapper --flag git commit -n -m x",
    # diff review round 2 ADV-11598-65..68
    "GIT=git; $GIT push --no-verify",
    "G=git; $G push --no-verify",
    "g${x}it push --no-verify",
    '$G commit -n -m x',
    'K=core.hooksPath; git -c "$K=/dev/null" commit -m x',
    'git --config-env="$X" commit -m x',
    'V=GIT_CONFIG_GLOBAL; env "$V=/dev/null" git commit -m x',
    'V=GIT_CONFIG_GLOBAL; export "$V=/dev/null"; git commit -m x',
    "bash -o posix -c 'git push --no-verify'",
    "bash -O extglob -c 'git push --no-verify'",
    "bash --rcfile f -c 'git push --no-verify'",
    "bash --init-file f -c 'git push --no-verify'",
    "bash +o history -c 'git push --no-verify'",
    "flock /tmp/l -c 'git push --no-verify'",
    "flock -w 5 /tmp/l -c 'git push --no-verify'",
    "watch 'git push --no-verify'",
    "script -q -c 'git push --no-verify' /dev/null",
    "git stash; git push origin 'stash@{0}':refs/heads/main",
    "git reset --soft stash@{0}",
    "git cherry-pick -m1 stash@{0}",
    "git branch -f main refs/stash",
    "git checkout -b x stash@{0}",
    # diff review round 3 ADV-11598-72..74
    "git rebase -x 'git -c core.hooksPath=/dev/null commit --amend --no-edit' HEAD~1",
    "git rebase --exec='git commit --amend --no-verify --no-edit' HEAD~2",
    "git rebase -i -x \"git push --no-verify\" HEAD~1",
    "git submodule foreach 'git push --no-verify'",
    "git submodule foreach --recursive git commit -n -m x",
    "git bisect run git commit -n -m x",
    "git filter-branch -f --tree-filter 'touch x' HEAD",
    "git filter-repo --path src",
    "git branch -f main stash^0",
    "git push origin stash~0:refs/heads/main",
    "git reset --hard 'stash^{commit}'",
    "git push origin +stash@{1}:refs/heads/x",
    # diff review round 4 ADV-11598-78/79
    "git submodule foreach git --git-dir=/tmp/x/.git commit -m x",
    "git submodule foreach git rebase --exec='git push --no-verify' HEAD~1",
    "git rebase -ix 'git push --no-verify' HEAD~1",
    "GIT_SEQUENCE_EDITOR='git push --no-verify #' git rebase -i HEAD~1",
    "git -c sequence.editor='git push --no-verify #' rebase -i HEAD~1",
    "git -c core.editor='git commit -n -m x' commit",
    "GIT_EDITOR='git push --no-verify' git commit",
    "export GIT_SEQUENCE_EDITOR='git push --no-verify #'; git rebase -i HEAD~1",
    "git -c core.sshCommand='git push --no-verify' fetch",
    # diff review round 5 ADV-11598-84..86
    "git config --global core.editor 'git push --no-verify #'",
    "git config sequence.editor 'git push --no-verify #'",
    "git config core.sshCommand 'git push --no-verify'",
    "GIT_EDITOR='git push --no-verify #'; export GIT_EDITOR",
    "EDITOR='git push --no-verify'",
    "export EV='git push --no-verify #'; git --config-env=sequence.editor=EV rebase -i HEAD~1",
    # rule 8 — existing aliases resolved
    "git ci -m x",
    "git ship",
    "git cm x -n",
]

ALLOW = [
    "git status",
    "git log --oneline -5",
    "git diff HEAD~1",
    "git commit -m 'never use --no-verify'",
    'git commit -m "--no-verify fix"',
    "git commit -m --no-verify",
    "git commit -F msg.txt",
    "git commit -m x -- path/one path/two",
    "git commit -uno -m x",
    "git commit -Skeyn -m x",
    "git commit --gpg-sign=keyn -m x",
    "git commit -am 'update notes'",
    "git commit -c HEAD",
    'git commit -m "$msg" -- a.txt',
    "git push origin main",
    "git push -n origin main",
    "git fetch -n",
    "git clean -n",
    "git merge --no-ff feature",
    "git merge -m 'use --no-verify never' feature",
    "git tag -m 'no --no-verify here' v1",
    "git -C /tmp/repo status",
    "git -c user.name=test commit -m x",
    "git -c color.ui=always diff",
    "git reset --soft HEAD@{1}",
    "git stash show stash@{0}",
    "git diff @{u}...",
    "git rev-parse @{upstream}",
    'git add "$f"',
    'git checkout -b "$branch"',
    "git log --format=%H -- $FILE",
    "git config --get core.hooksPath",
    "git config --global --get core.hooksPath",
    "git config --list --show-origin",
    "git config -l",
    "git config get core.hooksPath",
    "git config user.email t@t",
    "git config --global pull.rebase true",
    "git lg",
    "git lfs ls-files",
    "git stash",
    "git stash pop",
    "git hash-object -w file.txt",
    "git rebase origin/main",
    "git pull --rebase origin main",
    "git cherry-pick abc123",
    "git worktree add -b feat ../wt origin/main",
    "export PATH=\"$HOME/.local/bin:$PATH\" && pytest -q",
    "HOME=/tmp/fake bash tests/run.sh",
    "echo $HOME",
    "cat <<EOF > msg.txt\ngit commit --no-verify is forbidden\nEOF",
    "git commit -F - <<'EOF'\nrefuse git commit --no-verify\nEOF",
    "grep -rn -- '--no-verify' docs/",
    "ls -la",
    "python3 -m pytest -q",
    "which git",
    "brew install git",
    "grep -rn git docs/",
    "echo git status",
    "(cd /tmp && git status)",
    "{ git status; git log -1; }",
    "if git diff --quiet; then echo clean; fi",
    "for f in a b; do git add \"$f\"; done",
    "echo 'hello' | bash",
    "bash scripts/run.sh",
    "xcrun --sdk macosx git status",
    "GIT status",
    "$EDITOR notes.md",
    '"$PYTHON" -m pytest -q',
    "git stash",
    "git stash pop",
    "git stash list",
    "git checkout stash@{0} -- f.txt",
    'git -c user.name="$NAME" commit -m x',
    'export PATH="$HOME/bin:$PATH"',
    "bash -o pipefail -c 'git status'",
    "grep -rn no-verify docs/",
    "git rebase -x 'pytest -q' HEAD~3",
    "git rebase origin/main",
    "git submodule foreach git status",
    "git bisect run ./test.sh",
    "git push origin stash-cleanup",
    "git branch stashed-work",
    "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~2",
    "GIT_EDITOR=vim git commit",
    "git -c core.editor=nano commit",
    "git -c core.pager=cat log",
    "git submodule foreach --recursive git status",
    "git rebase -i HEAD~3",
    "git config --global core.editor vim",
    "EDITOR=nano",
    "git config core.pager 'less -R'",
    "git commit -m x 2>&1 | tail -3",
    "git push origin main >/dev/null 2>&1",
]


@pytest.mark.parametrize("cmd", BLOCK)
def test_block(cmd):
    assert judge(cmd) is not None, f"should refuse: {cmd!r}"


@pytest.mark.parametrize("cmd", ALLOW)
def test_allow(cmd):
    assert judge(cmd) is None, f"false positive: {cmd!r} → {judge(cmd)}"


def test_glob_refused_when_dash_file_present(tmp_path):
    (tmp_path / "--no-verify").write_text("")
    assert judge("git commit -m x *", cwd=str(tmp_path)) is not None
    assert judge("git commit -m x --no-ver?fy", cwd=str(tmp_path)) is not None


def test_glob_allowed_without_dash_file(tmp_path):
    (tmp_path / "a.txt").write_text("")
    assert judge("git commit -m x *.txt", cwd=str(tmp_path)) is None


def test_alias_resolution_uses_target_repo(tmp_path):
    seen = []

    def lookup(repo_dir, name):
        seen.append(repo_dir)
        return (1, "")

    DET.find_bypass("git -C /some/other/repo xyz", cwd=str(tmp_path), alias_lookup=lookup)
    DET.find_bypass("cd /second/repo && git xyz", cwd=str(tmp_path), alias_lookup=lookup)
    assert seen == ["/some/other/repo", "/second/repo"]


def test_alias_lookup_failure_refuses():
    r = DET.find_bypass("git xyz", alias_lookup=lambda d, n: (128, ""))
    assert r is not None and "alias" in r


def test_real_alias_lookup_against_git(tmp_path):
    """The default lookup really asks git, in the target repo."""
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "alias.zz", "commit --no-verify"],
                   check=True)
    assert DET.find_bypass("git zz -m x", cwd=str(tmp_path)) is not None
    assert DET.find_bypass(f"git -C {tmp_path} zz -m x", cwd="/") is not None


HOOKS = ["ops/scripts/pre-commit-score", "ops/scripts/post-commit-audit",
         "ops/scripts/pre-push-pull"]
SKIP_ENV = re.compile(r"\$\{?(SKIP_\w+|BYPASS_\w+|FORCE_\w+|NO_HOOK\w*|\w+_DISABLE)\b")


@pytest.mark.parametrize("hook", HOOKS)
def test_hooks_read_no_skip_env_var(hook):
    """Tripwire for the known naming pattern of a hook-honoured skip switch (SKIP_SCORE=1 was
    removed; pre-commit-score:17 and :1446 now only mention it in comments). Narrow by design:
    it cannot prove no differently-named switch is ever added (ADV-11598-34)."""
    offenders = []
    for no, line in enumerate((REPO / hook).read_text().splitlines(), 1):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        if SKIP_ENV.search(code):
            offenders.append(f"{hook}:{no}: {line.strip()}")
    assert not offenders, "\n".join(offenders)
