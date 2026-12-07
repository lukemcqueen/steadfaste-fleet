#!/usr/bin/env python3
"""git-hook-bypass — refuse git hook skips that an agent TYPES as a shell command.

    find_bypass(command, cwd=None) -> Optional[str]
        None when the command line carries no hook skip; otherwise a one-line reason.

Consumers: the Hermes governance enforcer (plugins/governance-enforcer, terminal tool gate) and
the Claude Code PreToolUse hook (ops/install/harnesses/claude-code/no-verify-hook.py). Both load
the DEPLOYED copy (~/.steadfaste-fleet/scripts/lib/git-hook-bypass.py, registered in
fleet-update.sh), never a checkout the session can edit, and both FAIL CLOSED: if this module
cannot be loaded, or find_bypass raises, they refuse any command matching their coarse
fallback pattern. Operator directive: loop-governance event #452; scope decision: event #455.

CONTRACT — a typed-command guard, not a sandbox
-----------------------------------------------
It refuses every hook skip expressed in the command text an agent submits, and the fleet has no
sanctioned skip path left (the 3-tolerated --no-verify debt and the agent-ip-submission
--no-verify commit were removed in the same change). It does NOT claim completeness: an agent
running as the operator's uid can write a program that execs git itself. Those classes are the
residuals below, each with the layer that backstops it (accepted by the operator, event #455):

  r1  a program that execs git itself: a script file (`bash deploy.sh`), a shell function
      defined in an earlier call, a non-shell interpreter (`python3 -c "subprocess..."`), a
      PATH-shadowing wrapper written to disk. Backstop: post-commit-audit logs a commit made by
      `git commit` with pre-commit skipped, and pre-push refuses pushing a logged commit; it
      does NOT see commits minted by plumbing inside such a program. In the fleet repo the
      pre-push review-receipt gate still needs a CLEAN review bound to the pushed blobs. Dev
      repos: a plumbing-minted commit inside a program has no backstop.
  r2  cherry-pick / rebase / am / revert replay commits without pre-commit by git design; the
      mandated `pull --rebase` workflow needs them. Backstop: commits replayed from branch
      history were gated when first made; that is NOT true of revert's inverse content, nor of
      a stash commit replayed by a ref that hides it (typing a stash revision — stash,
      stash@{n}, refs/stash, stash^0/~0/^{commit} — is refused, rule 7).
      Fleet repo: the pre-push review-receipt gate.
  r3  direct file edits of .git/config, .git/hooks/*, ~/.gitconfig. Backstop: the doctor's
      GLOBAL hooksPath check only; per-repo gap recorded as loop-governance event #448.
      Related (ADV-11598-64): the Hermes terminal tool keeps its shell cwd on the backend, not
      in the call args, so the enforcer resolves aliases (rule 8) and globs (rule 3) against
      the gateway's cwd. A repo-local skip alias can only exist through an r3 edit (writing one
      with `git config` is refused by rule 6); global aliases resolve the same from any cwd.
  r4  the pipeline marker (~/.steadfaste-fleet/state/.pipeline-commit) sanctions only commits
      whose every staged file is blocked_ips.{add,submit}; those still run the append-only,
      adversarial, secret and scoring gates, and pre-push re-checks the file set.
  r5  Claude Code: editing ~/.claude/settings*.json with non-Bash tools, or `disableAllHooks`,
      removes the hook. Backstop: the doctor reports a missing hook registration.

RULES (decided per shell segment, after a lexer that understands quotes, $'..', escapes,
redirections, heredocs, $(...), backticks, `bash -c`, `eval`, interpreter-fed heredocs)
  1  a non-argument token that is a prefix-abbreviation of --no-verify (`--no-verif`, ...).
  2  `-n` in a short-option cluster of `git commit` (option arguments are never flags:
     -m -F -C -c -t consume attached text or the next token; -u -S only attached text).
  3  for hook-relevant subcommands, a non-argument token still holding unexpanded shell syntax
     ($, backtick, brace expansion) — the flag it builds cannot be known; also an unquoted glob
     when the target dir holds an entry whose name starts with `-`.
  4  `-c` / `--config-env` (and clone/init `-c`/`--config`) setting core.hooksPath,
     include.path, includeIf.*.path, or an alias whose value trips a rule; `--git-dir`.
  5  protected environment: GIT_CONFIG_{GLOBAL,SYSTEM,PARAMETERS,COUNT,KEY_*,VALUE_*}, GIT_DIR,
     GIT_COMMON_DIR set/exported/unset anywhere; HOME / XDG_CONFIG_HOME exported, unset or
     standalone-assigned anywhere, or assigned on a git command (also when carried into
     `bash -c` / eval / heredoc); `env -i`, `env -u <protected>` or `sudo` in front of git.
  6  `git config` writes (any non-read form) to core.hooksPath, the core section, include*,
     or alias.*.
  7  hook-free commit creation / ref moves: commit-tree, send-pack, fast-import, mktag,
     update-ref, replace, filter-branch, filter-repo, hash-object -t commit|tag,
     stash create|store, and moving/publishing a stash revision. Command strings git
     runs itself (rebase -x, submodule foreach, bisect run, filter-branch filters, and
     command-valued config/env: core.editor, sequence.editor, GIT_SEQUENCE_EDITOR, pagers,
     ssh commands, external diff/merge tools) are judged like bash -c.
  8  an existing alias is resolved (`git config --get alias.<sub>` in the target repo) and its
     value judged by the same rules; lookup rc 1 = no alias (external command); other
     failures refuse.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Callable, Dict, List, Optional, Tuple

__all__ = ["find_bypass"]

# ── lexer ────────────────────────────────────────────────────────────────────

_SEP_OPS = ("&&", "||", "|&", ";;", ";", "|", "&", "\n")


class Tok:
    """One shell word. `value` is the literal text with quotes removed; flags record what the
    shell would still expand."""

    __slots__ = ("value", "raw", "quoted", "unexpanded", "glob", "brace", "subst")

    def __init__(self) -> None:
        self.value = ""
        self.raw = ""
        self.quoted = False       # any part quoted
        self.unexpanded = False   # $VAR, ${..}, $(..), backtick
        self.glob = False         # unquoted * ? [
        self.brace = False        # unquoted {a,b} / {x..y}
        self.subst: List[str] = []  # inner text of $(..), `..`, <(..), >(..)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"Tok({self.value!r})"


class Segment:
    __slots__ = ("words", "heredocs", "piped_from")

    def __init__(self) -> None:
        self.words: List[Tok] = []
        self.heredocs: List[str] = []           # heredoc bodies and here-strings (<<<)
        self.piped_from: Optional["Segment"] = None  # producer when this segment follows `|`


_ANSI_C = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "a": "\a",
           "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "v": "\v"}


def _match_paren(s: str, i: int) -> int:
    """Index just past the `)` matching the `(` at s[i-1]; quote-aware; len(s) if unbalanced."""
    depth = 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            i = len(s) if j < 0 else j + 1
            continue
        if c == '"':
            i += 1
            while i < len(s) and s[i] != '"':
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(s)


def _has_brace_expansion(raw_unquoted: str) -> bool:
    """True for an unquoted {a,b} or {x..y} that bash would expand (not @{1}, ${x})."""
    i = 0
    while i < len(raw_unquoted):
        if raw_unquoted[i] == "{" and (i == 0 or raw_unquoted[i - 1] not in "$@"):
            depth, j, top = 1, i + 1, False
            while j < len(raw_unquoted) and depth:
                c = raw_unquoted[j]
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                elif depth == 1 and (c == "," or raw_unquoted.startswith("..", j)):
                    top = True
                j += 1
            if depth == 0 and top:
                return True
        i += 1
    return False


def lex(src: str) -> List[Segment]:
    """Split a command string into segments of words. Redirections are dropped from argv;
    heredoc bodies are attached to the segment that opened them."""
    segs: List[Segment] = [Segment()]
    pending_heredocs: List[Tuple[Segment, str, bool]] = []  # (segment, delimiter, strip_tabs)
    i, n = 0, len(src)
    tok: Optional[Tok] = None
    unquoted_raw = ""
    skip_next_word = False  # word after a file redirection is the target, not argv
    herestring_next = False  # word after <<< is stdin text: kept as a heredoc body

    def finish() -> None:
        nonlocal tok, unquoted_raw, skip_next_word, herestring_next
        if tok is not None:
            if _has_brace_expansion(unquoted_raw):
                tok.brace = True
            if skip_next_word:
                skip_next_word = False
                if herestring_next:
                    herestring_next = False
                    segs[-1].heredocs.append(tok.value)
                    for inner in tok.subst:
                        segs[-1].heredocs.append(inner)
            else:
                segs[-1].words.append(tok)
        tok = None
        unquoted_raw = ""

    def cur() -> Tok:
        nonlocal tok
        if tok is None:
            tok = Tok()
        return tok

    def read_heredoc_bodies(pos: int) -> int:
        """At the start of a line: consume pending heredoc bodies; return new position."""
        for seg, delim, strip in pending_heredocs:
            body: List[str] = []
            while pos <= n:
                end = src.find("\n", pos)
                line = src[pos:] if end < 0 else src[pos:end]
                pos = n + 1 if end < 0 else end + 1
                cmp_line = line.lstrip("\t") if strip else line
                if cmp_line == delim:
                    break
                body.append(line)
            seg.heredocs.append("\n".join(body))
        pending_heredocs.clear()
        return min(pos, n)

    while i < n:
        c = src[i]
        # whitespace
        if c in " \t":
            finish()
            i += 1
            continue
        # comment at word start
        if c == "#" and tok is None:
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        # line continuation
        if c == "\\" and i + 1 < n and src[i + 1] == "\n":
            i += 2
            continue
        # separators
        if c == "\n" or c in ";&|":
            op = next((o for o in _SEP_OPS if src.startswith(o, i)), c)
            # `&>` and `>&` are redirections, handled below; `&` alone separates
            if c == "&" and src.startswith("&>", i):
                finish()
                i += 3 if src.startswith("&>>", i) else 2
                skip_next_word = True
                continue
            finish()
            skip_next_word = False
            herestring_next = False
            producer = segs[-1]
            segs.append(Segment())
            if op in ("|", "|&"):
                segs[-1].piped_from = producer
            i += len(op)
            if op == "\n" and pending_heredocs:
                i = read_heredoc_bodies(i)
            continue
        # process substitution <( ) >( )
        if c in "<>" and i + 1 < n and src[i + 1] == "(":
            end = _match_paren(src, i + 2)
            t = cur()
            t.unexpanded = True
            t.subst.append(src[i + 2:end - 1])
            t.raw += src[i:end]
            i = end
            continue
        # redirections: [n]> [n]>> [n]< <<< [n]>&m [n]<&m >|
        m = re.match(r"(\d*)(>>|>\||>&|<&|<<<|<<-|<<|>|<)", src[i:])
        if m and (tok is None or (m.group(1) and tok.raw == "" )):
            op = m.group(2)
            finish()
            i += m.end()
            if op in ("<<", "<<-"):
                # heredoc delimiter word
                while i < n and src[i] in " \t":
                    i += 1
                dm = re.match(r"""(['"]?)([^\s'";&|<>()]+)\1""", src[i:])
                if dm:
                    pending_heredocs.append((segs[-1], dm.group(2), op == "<<-"))
                    i += dm.end()
                continue
            if op in (">&", "<&"):
                fd = re.match(r"\d+-?|-", src[i:])
                if fd:
                    i += fd.end()
                    continue
            if op == "<<<":
                herestring_next = True
            skip_next_word = True
            continue
        if c.isdigit() and tok is None:
            # a leading fd number directly before a redirection operator
            m2 = re.match(r"\d+(?=>|<)", src[i:])
            if m2:
                i += m2.end()
                continue
        # quoting
        if c == "'":
            j = src.find("'", i + 1)
            j = n if j < 0 else j
            t = cur()
            t.value += src[i + 1:j]
            t.raw += src[i:j + 1]
            t.quoted = True
            i = j + 1
            continue
        if c == "$" and src.startswith("$'", i):
            j, buf = i + 2, ""
            while j < n and src[j] != "'":
                if src[j] == "\\" and j + 1 < n:
                    buf += _ANSI_C.get(src[j + 1], src[j + 1])
                    j += 2
                else:
                    buf += src[j]
                    j += 1
            t = cur()
            t.value += buf
            t.raw += src[i:j + 1]
            t.quoted = True
            i = j + 1
            continue
        if c == '"':
            t = cur()
            t.quoted = True
            j = i + 1
            while j < n and src[j] != '"':
                if src[j] == "\\" and j + 1 < n:
                    t.value += src[j + 1] if src[j + 1] in '"\\$`\n' else src[j:j + 2]
                    j += 2
                    continue
                if src[j] == "$" or src[j] == "`":
                    j = _read_expansion(src, j, t)
                    continue
                t.value += src[j]
                j += 1
            t.raw += src[i:j + 1]
            i = j + 1
            continue
        if c == "\\" and i + 1 < n:
            t = cur()
            t.value += src[i + 1]
            t.raw += src[i:i + 2]
            t.quoted = True
            i += 2
            continue
        if c == "$" or c == "`":
            t = cur()
            start = i
            i = _read_expansion(src, i, t)
            t.raw += src[start:i]
            continue
        # unquoted ( and ) group commands: `(git push ...)` — they end the current word and
        # start a new command position (ADV-11598-56b). $( and <( were consumed above.
        if c in "()":
            finish()
            skip_next_word = False
            segs.append(Segment())
            i += 1
            continue
        # plain char
        t = cur()
        if c in "*?[":
            t.glob = True
        t.value += c
        t.raw += c
        unquoted_raw += c
        i += 1
    finish()
    if pending_heredocs:
        read_heredoc_bodies(n)
    return [s for s in segs if s.words or s.heredocs]


def _read_expansion(src: str, i: int, t: Tok) -> int:
    """Consume $VAR / ${...} / $(...) / `...` starting at src[i]; mark the token; return end."""
    n = len(src)
    if src[i] == "`":
        t.unexpanded = True
        j = i + 1
        while j < n and src[j] != "`":
            j += 2 if src[j] == "\\" else 1
        t.subst.append(src[i + 1:j])
        t.value += "\x00"
        return min(j + 1, n)
    if src.startswith("$((", i):
        t.unexpanded = True
        end = _match_paren(src, i + 2)
        t.value += "\x00"
        return end
    if src.startswith("$(", i):
        t.unexpanded = True
        end = _match_paren(src, i + 2)
        t.subst.append(src[i + 2:end - 1])
        t.value += "\x00"
        return end
    if src.startswith("${", i):
        t.unexpanded = True
        j = src.find("}", i)
        j = n - 1 if j < 0 else j
        t.value += "\x00"
        return j + 1
    m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])", src[i:])
    if m:
        t.unexpanded = True
        t.value += "\x00"
        return i + m.end()
    t.value += "$"  # a lone `$` is literal
    return i + 1


# ── policy tables ────────────────────────────────────────────────────────────

_PROTECTED_ALWAYS = re.compile(
    r"^(GIT_CONFIG_GLOBAL|GIT_CONFIG_SYSTEM|GIT_CONFIG_PARAMETERS|GIT_CONFIG_COUNT|"
    r"GIT_CONFIG_KEY_\w*|GIT_CONFIG_VALUE_\w*|GIT_DIR|GIT_COMMON_DIR)$")
_PROTECTED_HOME = {"HOME", "XDG_CONFIG_HOME"}
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$", re.S)


def _expanded_name(tok: "Tok") -> bool:
    """True when the part of the word before the first '=' contains an expansion, e.g.
    `"$V=/dev/null"` or `$K=x`: the name git/env/export sees is unknown here (ADV-11598-65)."""
    head = tok.raw.split("=", 1)[0]
    return tok.unexpanded and ("$" in head or "`" in head)
_INTERPRETERS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish"}
_HOOK_RELEVANT = {"commit", "push", "merge", "rebase", "am", "cherry-pick", "revert", "pull",
                  "config", "clone", "init", "submodule"}
_PLUMBING = {"commit-tree", "send-pack", "fast-import", "mktag", "update-ref", "replace",
             "filter-branch", "filter-repo"}  # history rewriters write new content (ADV-73)
_STASH_REV = re.compile(r"^\+?(?:refs/)?stash(?:@\{[^}]*\})?(?:[~^].*)?$")


def _is_stash_rev(v: str) -> bool:
    """`stash`, `stash@{1}`, `refs/stash`, `stash^0`, `stash~0`, `stash^{commit}`, also as the
    source of a refspec (`stash~0:refs/heads/main`) (ADV-11598-74)."""
    return bool(_STASH_REV.match(v.split(":", 1)[0])) if v else False
_BUILTINS = set("""
add am annotate apply archive bisect blame branch bundle cat-file check-attr check-ignore
check-mailmap check-ref-format checkout checkout-index cherry cherry-pick citool clean clone
column commit commit-graph commit-tree config count-objects credential describe diff
diff-files diff-index diff-tree difftool fast-export fast-import fetch fetch-pack filter-branch
fmt-merge-msg for-each-ref for-each-repo format-patch fsck gc get-tar-commit-id grep gui
hash-object help hook index-pack init instaweb interpret-trailers log ls-files ls-remote
ls-tree mailinfo mailsplit maintenance merge merge-base merge-file merge-index merge-tree
mktag mktree multi-pack-index mv name-rev notes pack-objects pack-redundant pack-refs
patch-id prune prune-packed pull push range-diff read-tree rebase reflog remote repack
replace request-pull rerere reset restore rev-list rev-parse revert rm send-email send-pack
shortlog show show-branch show-index show-ref sparse-checkout stage stash status stripspace
submodule switch symbolic-ref tag unpack-file unpack-objects update-index update-ref
update-server-info var verify-commit verify-pack verify-tag version whatchanged worktree
write-tree backfill replay
""".split())
# git commit options whose argument is REQUIRED (attached or next token) / OPTIONAL (attached only)
_COMMIT_REQ_SHORT = set("mFCct")
_COMMIT_OPT_SHORT = set("uS")
_COMMIT_REQ_LONG = {"--message", "--file", "--author", "--date", "--template", "--reuse-message",
                    "--reedit-message", "--fixup", "--squash", "--cleanup", "--pathspec-from-file",
                    "--trailer"}
_MSG_REQ_SHORT = {"merge": set("mF"), "tag": set("mFu"), "notes": set("mFCc")}
_MSG_REQ_LONG = {"--message", "--file"}
_GLOBAL_WITH_ARG = {"-C", "-c", "--config-env", "--work-tree", "--namespace", "--exec-path",
                    "--super-prefix", "--list-cmds", "--attr-source"}
_WRAPPERS_SIMPLE = {"command", "builtin", "nohup", "time", "noglob", "chronic", "setsid",
                    "unbuffer", "stdbuf", "caffeinate", "ionice", "chrt", "taskset", "xcrun",
                    "arch", "watch", "sg", "doas", "flock", "exec", "nice"}
# options that consume the NEXT token, per wrapper (an attached form like -n5 is one token)
_WRAPPER_OPT_ARGS = {
    "exec": {"-a"}, "nice": {"-n", "--adjustment"}, "ionice": {"-c", "-n", "-p", "-t"},
    "chrt": {"-p"}, "taskset": {"-p", "-c"}, "xcrun": {"--sdk", "-sdk", "--toolchain",
    "-toolchain", "--log"}, "arch": {"-arch", "-e"}, "watch": {"-n", "--interval", "-d"},
    "caffeinate": {"-t", "-w"}, "stdbuf": {"-i", "-o", "-e"}, "flock": {"-w", "-E", "-c"},
    "time": {"-o", "-f"}, "sg": set(),
}
_CMD_KEYWORDS = {"{", "}", "!", "if", "then", "elif", "else", "fi", "do", "done", "while",
                 "until", "coproc", "case", "esac"}

_AliasLookup = Callable[[str, str], Tuple[int, str]]


def _default_alias_lookup(repo_dir: str, name: str) -> Tuple[int, str]:
    """(rc, value) of `git -C repo_dir config --get alias.<name>`; rc 128/124 on failure."""
    try:
        p = subprocess.run(["git", "-C", repo_dir or ".", "config", "--get", f"alias.{name}"],
                           capture_output=True, text=True, timeout=2)
        return p.returncode, (p.stdout or "").strip()
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 128, ""


def _is_no_verify(word: str) -> bool:
    w = word.split("=", 1)[0].lower()
    return len(w) >= 5 and w.startswith("--no-v") and "--no-verify".startswith(w)


# Config keys / environment variables whose value is a command git itself runs: judged like
# `bash -c` (ADV-11598-79). `git -c sequence.editor='git push --no-verify #' rebase -i`.
_CMD_CONFIG_KEYS = re.compile(
    r"^(?:core\.(?:editor|pager|sshcommand|fsmonitor)|sequence\.editor|diff\.external"
    r"|pager\..+|(?:diff|merge)tool\..+\.cmd|credential\.helper|gpg\.program"
    r"|filter\..+\.(?:clean|smudge|process)|(?:diff|merge)\..+\.(?:command|driver|textconv))$")
_CMD_ENV_VARS = {"GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "GIT_SSH_COMMAND",
                 "GIT_SSH", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "EDITOR", "VISUAL", "PAGER"}


def _command_value_bad(value: Optional[str], ctx: "_Ctx", depth: int) -> Optional[str]:
    if not value or depth > 8:
        return None
    return _scan(value.lstrip("!"), ctx, depth + 1)


def _config_key_bad(key: str, value: Optional[str], ctx: "_Ctx", depth: int) -> Optional[str]:
    k = key.strip().lower()
    if _CMD_CONFIG_KEYS.match(k):
        r = _command_value_bad(value, ctx, depth)
        if r:
            return f"sets {key} to a command that {r}"
    if k == "core.hookspath":
        return f"sets core.hooksPath ({key})"
    if k == "include.path" or (k.startswith("includeif.") and k.endswith(".path")):
        return f"sets {key}, which can load a config that disables hooks"
    if k.startswith("alias."):
        if value is None:
            return f"writes {key}"
        reason = _judge_alias_value(value, [], ctx, depth)
        if reason:
            return f"alias {key} → {reason}"
    return None


def _judge_alias_value(value: str, args_text: List[str], ctx: "_Ctx", depth: int) -> Optional[str]:
    tail = " ".join(_shell_quote(a) for a in args_text)
    if value.startswith("!"):
        return _scan(value[1:] + (" " + tail if tail else ""), ctx.child(), depth + 1)
    return _scan("git " + value + (" " + tail if tail else ""), ctx.child(), depth + 1)


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


class _Ctx:
    def __init__(self, cwd: str, env: Optional[Dict[str, Optional[str]]], lookup: _AliasLookup,
                 inherited_allexport: bool = False) -> None:
        self.cwd = cwd
        self.env: Dict[str, Optional[str]] = dict(env or {})  # None = unset
        self.lookup = lookup
        self.allexport = inherited_allexport
        self.last_cd: Optional[str] = None

    def child(self, extra_env: Optional[Dict[str, Optional[str]]] = None) -> "_Ctx":
        c = _Ctx(self.last_cd or self.cwd, {**self.env, **(extra_env or {})}, self.lookup,
                 self.allexport)
        return c


def _resolve_dir(base: str, d: str) -> str:
    d = os.path.expanduser(d)
    return os.path.normpath(d if os.path.isabs(d) else os.path.join(base or ".", d))


def _dir_has_dash_entry(d: str) -> bool:
    try:
        return any(name.startswith("-") for name in os.listdir(d or "."))
    except OSError:
        return True  # cannot check → assume the worst


# ── analysis ─────────────────────────────────────────────────────────────────

def _scan(command: str, ctx: _Ctx, depth: int = 0) -> Optional[str]:
    if depth > 8:
        return "command nests shells/aliases too deeply to verify"
    for seg in lex(command):
        reason = _scan_segment(seg, ctx, depth)
        if reason:
            return reason
    return None


def _scan_segment(seg: Segment, ctx: _Ctx, depth: int) -> Optional[str]:
    words = seg.words
    # Recurse into every command substitution first: its inner text is a command.
    for w in words:
        for inner in w.subst:
            r = _scan(inner, ctx.child(), depth + 1)
            if r:
                return r
    # shell keywords and grouping in command position: `{ git ...; }`, `! git ...`,
    # `if ...; then git ...; fi`, `for ...; do git ...; done` (ADV-11598-56b)
    words = list(words)
    while words and not words[0].quoted and words[0].value in _CMD_KEYWORDS:
        words = words[1:]
    if not words:
        return None

    # leading assignments
    prefix_env: Dict[str, Optional[str]] = {}
    k = 0
    # NAME=value where NAME is unquoted (the value may be quoted: X="a b" is still an assignment)
    while k < len(words) and _ASSIGN.match(words[k].raw):
        name = _ASSIGN.match(words[k].raw).group(1)
        prefix_env[name] = words[k].value.split("=", 1)[1]
        k += 1
    for name in prefix_env:
        if _PROTECTED_ALWAYS.match(name):
            return f"sets {name}, which changes where git reads hooks/config"
        if name in _CMD_ENV_VARS:
            # judged at assignment: `EDITOR='git push --no-verify'` then a later `export EDITOR`
            # or an already-exported EDITOR would hand it to git (ADV-11598-85)
            r = _command_value_bad(prefix_env[name], ctx, depth)
            if r:
                return f"sets {name} to a command that {r}"
    if k == len(words):
        # standalone assignment(s): in a persistent shell these change the session itself
        for name in prefix_env:
            if name in _PROTECTED_HOME:
                return f"assigns {name} for the shell session, which changes git's global config"
        return None

    env_mut: Dict[str, Optional[str]] = dict(prefix_env)
    env_cleared = False
    sudo = False
    rest = words[k:]

    # export / declare / unset / set -a
    head = rest[0].value
    if head in ("export", "declare", "typeset", "local", "readonly", "unset", "set"):
        return _check_env_builtin(head, rest[1:], ctx)
    if head == "cd" and len(rest) > 1:
        ctx.last_cd = _resolve_dir(ctx.last_cd or ctx.cwd, rest[1].value)
        return None

    # wrappers
    while rest:
        w = rest[0].value
        base = os.path.basename(w)
        if base == "env":
            rest = rest[1:]
            while rest:
                v = rest[0].value
                if v in ("-i", "--ignore-environment", "-"):
                    env_cleared = True
                    rest = rest[1:]
                elif v in ("-u", "--unset"):
                    if len(rest) > 1:
                        env_mut[rest[1].value] = None
                    rest = rest[2:]
                elif v.startswith("--unset="):
                    env_mut[v.split("=", 1)[1]] = None
                    rest = rest[1:]
                elif v.startswith("-u") and len(v) > 2:
                    env_mut[v[2:]] = None
                    rest = rest[1:]
                elif v in ("-C", "--chdir", "-S", "--split-string", "-P"):
                    if v in ("-S", "--split-string") and len(rest) > 1:
                        r = _scan(rest[1].value, ctx.child(env_mut), depth + 1)
                        if r:
                            return r
                    rest = rest[2:]
                elif v.startswith("-"):
                    rest = rest[1:]
                elif "=" in rest[0].raw and _expanded_name(rest[0]):
                    return "`env` sets a variable whose name is only known at run time"
                elif _ASSIGN.match(v):
                    name = _ASSIGN.match(v).group(1)
                    if _PROTECTED_ALWAYS.match(name):
                        return f"sets {name}, which changes where git reads hooks/config"
                    env_mut[name] = v.split("=", 1)[1]
                    rest = rest[1:]
                else:
                    break
            continue
        if base in ("sudo", "doas"):
            sudo = True
            rest = rest[1:]
            while rest and rest[0].value.startswith("-"):
                opt = rest[0].value
                rest = rest[1:]
                if opt in ("-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T") and rest:
                    rest = rest[1:]
            continue
        if base in _WRAPPERS_SIMPLE:
            arity = _WRAPPER_OPT_ARGS.get(base, set())
            rest = rest[1:]
            while rest and rest[0].value.startswith("-") and rest[0].value != "-":
                opt = rest[0].value
                rest = rest[1:]
                if opt == "--":
                    break
                if base == "flock" and opt in ("-c", "--command") and rest:
                    # flock FILE -c 'cmd' runs cmd through sh -c (ADV-11598-67)
                    r = _scan(rest[0].value, ctx.child(env_mut), depth + 1)
                    if r:
                        return r
                    return None
                if opt in arity and rest:
                    rest = rest[1:]
            if base == "flock" and rest and not rest[0].value.startswith("-"):
                rest = rest[1:]  # lock file
                if len(rest) > 1 and rest[0].value in ("-c", "--command"):
                    return _scan(rest[1].value, ctx.child(env_mut), depth + 1)
            if base == "watch" and rest:
                # watch runs its argument string through sh -c
                r = _scan(" ".join(t.value for t in rest), ctx.child(env_mut), depth + 1)
                if r:
                    return r
                return None
            continue
        if base == "su":
            for j, t in enumerate(rest):
                if t.value in ("-c", "--command") and j + 1 < len(rest):
                    r = _scan(rest[j + 1].value, ctx.child(env_mut), depth + 1)
                    if r:
                        return r
            return None
        if base in ("timeout", "gtimeout"):
            rest = rest[1:]
            while rest and rest[0].value.startswith("-"):
                opt = rest[0].value
                rest = rest[1:]
                if opt in ("-s", "--signal", "-k", "--kill-after") and rest:
                    rest = rest[1:]
            rest = rest[1:]  # duration
            continue
        if base == "xargs":
            rest = rest[1:]
            while rest and rest[0].value.startswith("-"):
                opt = rest[0].value
                rest = rest[1:]
                if opt in ("-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "-i") and rest:
                    rest = rest[1:]
            continue
        if base == "find":
            for idx, t in enumerate(rest):
                if t.value in ("-exec", "-execdir", "-ok", "-okdir"):
                    inner = []
                    for u in rest[idx + 1:]:
                        if u.value in (";", "+"):
                            break
                        inner.append(u.value)
                    r = _scan(" ".join(_shell_quote(x) for x in inner), ctx.child(env_mut), depth + 1)
                    if r:
                        return r
            return None
        break
    if not rest:
        return None

    prog_tok = rest[0]
    # case-insensitive: on macOS's default APFS, `GIT` and `Bash` resolve to git/bash (ADV-56d)
    prog = os.path.basename(prog_tok.value).lower()
    args = rest[1:]

    # interpreters: recurse with the env this segment sets (carried, ADV-36c). A script that
    # arrives on stdin — heredoc, here-string, a pipe, process substitution — is judged too:
    # for a pipe the producer's literal words are the script text (`echo 'git ...' | bash`).
    if prog in _INTERPRETERS or prog in ("eval", "source", "."):
        sub = ctx.child(env_mut)
        script_given = False
        if prog in _INTERPRETERS:
            skip = False
            for idx, t in enumerate(args):
                if skip:
                    skip = False
                    continue
                # options with an argument (`bash -o posix -c ...`, ADV-11598-66)
                if t.value in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                    skip = True
                    continue
                if t.value.startswith("+"):
                    continue
                if t.value == "-c" or (t.value.startswith("-") and not t.value.startswith("--")
                                       and "c" in t.value[1:]):
                    script_given = True
                    if idx + 1 < len(args):
                        r = _scan(args[idx + 1].value, sub, depth + 1)
                        if r:
                            return r
                        for inner in args[idx + 1].subst:
                            r = _scan_produced(inner, sub, depth + 1)
                            if r:
                                return r
                    break
                if not t.value.startswith("-"):
                    script_given = True  # a script FILE: residual r1
                    for inner in t.subst:   # bash <(echo 'git ...')
                        r = _scan_produced(inner, sub, depth + 1)
                        if r:
                            return r
                    break
        else:
            if prog == "eval":
                r = _scan(" ".join(t.value for t in args), sub, depth + 1)
                if r:
                    return r
            for t in args:
                for inner in t.subst:  # eval "$(printf ...)", source <(echo ...)
                    r = _scan_produced(inner, sub, depth + 1)
                    if r:
                        return r
        for body in seg.heredocs:
            r = _scan(body, sub, depth + 1)
            if r:
                return r
        if not script_given and seg.piped_from is not None:
            r = _scan_produced_segment(seg.piped_from, sub, depth + 1)
            if r:
                return r
        return None

    # is it git?
    is_git = prog == "git" or prog.startswith("git-")  # prog is lower-cased above
    if not is_git and prog_tok.unexpanded and (
            "git" in prog_tok.raw.lower() or _used_like_git(args)):
        is_git = True
        if not prog_tok.value.replace("\x00", "").strip():
            # `$(command -v git) commit ...` — program word from a substitution
            prog = "git"
    if not is_git:
        # Unlisted wrapper (`xyz --opt git push --no-verify`, `ssh h git ...`): judge the words
        # from the first literal git word on. Only an actual skip is refused, so `which git`,
        # `brew install git` or `grep git f` pass (ADV-11598-57).
        for j, t in enumerate(rest[1:], start=1):
            # `script -q -c 'cmd' f`, `xyz -c 'cmd'`: a -c string is a command (ADV-11598-67)
            if t.value in ("-c", "--command") and j + 1 < len(rest):
                r = _scan(rest[j + 1].value, ctx.child(env_mut), depth + 1)
                if r:
                    return r
            b = os.path.basename(t.value).lower()
            if not t.unexpanded and (b == "git" or b.startswith("git-")):
                return _scan(" ".join(u.raw for u in rest[j:]), ctx.child(env_mut), depth + 1)
        return None

    # environment on a git command
    full_env = {**ctx.env, **env_mut}
    for name in _CMD_ENV_VARS & set(full_env):
        r = _command_value_bad(full_env[name], ctx, depth)
        if r:
            return f"{name} makes git run a command that {r}"
    for name, val in full_env.items():
        if _PROTECTED_ALWAYS.match(name):
            return f"runs git with {name} overridden"
        if name in _PROTECTED_HOME:
            return f"runs git with {name} {'unset' if val is None else 'overridden'}, which drops the fleet's global hooksPath"
    if env_cleared:
        return "runs git under `env -i`, which drops HOME and the fleet's global hooksPath"
    if sudo:
        return "runs git through sudo/doas, which reads another user's git config"

    if prog.startswith("git-") and prog != "git":
        sub_name = prog[4:]
        return _judge_git(sub_name, args, ctx, depth, repo_dir=ctx.last_cd or ctx.cwd,
                          sub_tok=prog_tok)

    # global options
    repo_dir = ctx.last_cd or ctx.cwd
    idx = 0
    while idx < len(args):
        t = args[idx]
        v = t.value
        if not v.startswith("-"):
            break
        if _is_no_verify(v):
            return f"`{v}` skips git hooks"
        name = v.split("=", 1)[0]
        if name == "--git-dir":
            return "`--git-dir` points git at a repository with different hooks/config"
        has_inline = "=" in v and name.startswith("--")
        if name in ("-c",) or (v.startswith("-c") and len(v) > 2 and not v.startswith("--")):
            ktok = t if len(v) > 2 else (args[idx + 1] if idx + 1 < len(args) else None)
            if ktok is not None and _expanded_name(ktok):
                return "`git -c` sets a config key that is only known at run time"
            kv = v[2:] if len(v) > 2 else (args[idx + 1].value if idx + 1 < len(args) else "")
            key, _, val = kv.partition("=")
            r = _config_key_bad(key, val, ctx, depth)
            if r:
                return f"`git -c` {r}"
            idx += 1 if len(v) > 2 else 2
            continue
        if name == "--config-env":
            ktok = t if has_inline else (args[idx + 1] if idx + 1 < len(args) else None)
            if ktok is not None and ktok.unexpanded:
                return "`git --config-env` takes a key/variable that is only known at run time"
            kv = v.split("=", 1)[1] if has_inline else (args[idx + 1].value if idx + 1 < len(args) else "")
            key, _, _var = kv.partition("=")
            if _CMD_CONFIG_KEYS.match(key.strip().lower()):
                return f"`git --config-env` sets {key} to a command read from a variable"
            r = _config_key_bad(key, None if key.lower().startswith("alias.") else "", ctx, depth)
            if r:
                return f"`git --config-env` {r}"
            idx += 1 if has_inline else 2
            continue
        if name == "-C":
            if idx + 1 < len(args):
                repo_dir = _resolve_dir(repo_dir, args[idx + 1].value)
            idx += 2
            continue
        if name in _GLOBAL_WITH_ARG and not has_inline:
            idx += 2
            continue
        idx += 1
    if idx >= len(args):
        return None
    sub_tok = args[idx]
    if sub_tok.unexpanded or sub_tok.brace:
        return "git subcommand is built from shell expansion, so what runs cannot be checked"
    return _judge_git(sub_tok.value, args[idx + 1:], ctx, depth, repo_dir=repo_dir, sub_tok=sub_tok)


def _used_like_git(args: List[Tok]) -> bool:
    """A program word only known at run time (`$G push --no-verify`, `g${x}it commit -n`) is
    judged as git when its arguments look like a git call: a no-verify spelling, a `-c`
    config, or a hook-running subcommand first (ADV-11598-65). `$EDITOR file` is not."""
    if not args:
        return False
    first = args[0].value
    if first in _HOOK_RELEVANT or first.startswith("-c") or first == "--config-env":
        return True
    return any(_is_no_verify(a.value) for a in args)


def _scan_produced_segment(seg: Segment, ctx: _Ctx, depth: int) -> Optional[str]:
    """A segment whose OUTPUT becomes a script (piped into a shell): its literal words and
    heredocs are the candidate script text (echo/printf/cat <<EOF). Anything it reads from a
    file is residual r1."""
    for w in seg.words[1:]:
        r = _scan(w.value.replace("\\n", "\n"), ctx, depth + 1)
        if r:
            return r
        for inner in w.subst:
            r = _scan_produced(inner, ctx, depth + 1)
            if r:
                return r
    for body in seg.heredocs:
        r = _scan(body, ctx, depth + 1)
        if r:
            return r
    return None


def _scan_produced(command: str, ctx: _Ctx, depth: int) -> Optional[str]:
    """The output of `command` will be executed (eval "$(...)", source <(...), bash -c
    "$(...)"): judge the command itself and every segment's produced text."""
    if depth > 8:
        return "command nests shells/substitutions too deeply to verify"
    r = _scan(command, ctx, depth)
    if r:
        return r
    for seg in lex(command):
        r = _scan_produced_segment(seg, ctx, depth)
        if r:
            return r
    return None


def _check_env_builtin(head: str, args: List[Tok], ctx: _Ctx) -> Optional[str]:
    if head == "set":
        if any(a.value in ("-a", "-o") or (a.value.startswith("-") and "a" in a.value[1:])
               for a in args):
            ctx.allexport = True
        return None
    exporting = head == "export" or any(
        a.value.startswith("-") and "x" in a.value[1:] for a in args)
    for a in args:
        if a.value.startswith("-") and head != "unset":
            continue
        if _expanded_name(a) or (head == "unset" and a.unexpanded):
            return f"`{head}` names a variable that is only known at run time"
        name = a.value.split("=", 1)[0]
        if _PROTECTED_ALWAYS.match(name):
            return f"`{head} {name}` changes where git reads hooks/config"
        if name in _CMD_ENV_VARS and "=" in a.value and head != "unset":
            # `export GIT_SEQUENCE_EDITOR='git push --no-verify #'` (ADV-11598-79)
            r = _command_value_bad(a.value.split("=", 1)[1], ctx, 1)
            if r:
                return f"`{head} {name}` makes git run a command that {r}"
        if name in _PROTECTED_HOME and (head == "unset" or exporting or ctx.allexport
                                        or "=" in a.value):
            return f"`{head} {name}` changes git's global config (and the fleet hooksPath) for the session"
    return None


def _git_command_strings(sub_l: str, args: List[Tok]) -> List[str]:
    """Shell command text git itself will run: rebase -x/--exec, submodule foreach,
    bisect run, filter-branch --*-filter (ADV-11598-72)."""
    out: List[str] = []
    vals = [a.value for a in args]
    if sub_l == "rebase":
        for i, v in enumerate(vals):
            if v in ("-x", "--exec") and i + 1 < len(vals):
                out.append(vals[i + 1])
            elif v.startswith("--exec="):
                out.append(v.split("=", 1)[1])
            elif v.startswith("-x") and len(v) > 2:
                out.append(v[2:])
            elif re.match(r"^-[A-Za-z]+$", v) and "x" in v[1:]:
                # short cluster `-ix CMD` / `-xi`? git: x takes the rest of the cluster, or
                # the next word when x is last (ADV-11598-78)
                tail = v[v.index("x", 1) + 1:]
                if tail:
                    out.append(tail)
                elif i + 1 < len(vals):
                    out.append(vals[i + 1])
    elif sub_l == "submodule" and "foreach" in vals:
        rest = args[vals.index("foreach") + 1:]
        while rest and rest[0].value in ("--recursive", "--quiet", "-q"):
            rest = rest[1:]  # foreach's OWN options only (ADV-11598-78)
        if rest:
            out.append(" ".join(t.raw for t in rest) if len(rest) > 1 else rest[0].value)
    elif sub_l == "bisect" and vals[:1] == ["run"] and len(vals) > 1:
        out.append(" ".join(vals[1:]))
    elif sub_l == "filter-branch":
        for i, v in enumerate(vals):
            if v.startswith("--") and v.endswith("-filter") and i + 1 < len(vals):
                out.append(vals[i + 1])
    return out


def _judge_git(sub: str, args: List[Tok], ctx: _Ctx, depth: int, *, repo_dir: str,
               sub_tok: Tok) -> Optional[str]:
    sub_l = sub.lower()
    for text in _git_command_strings(sub_l, args):
        r = _scan(text, ctx, depth + 1)
        if r:
            return r
    # rule 7 — hook-free commit creation / ref moves
    if sub_l in _PLUMBING:
        return f"`git {sub}` creates commits or moves refs without running hooks"
    if sub_l == "hash-object":
        vals = [a.value for a in args]
        for i, v in enumerate(vals):
            if v in ("-t", "--type") and i + 1 < len(vals) and vals[i + 1] in ("commit", "tag"):
                return "`git hash-object -t commit|tag` mints a commit without running hooks"
            if v in ("-tcommit", "-ttag", "--type=commit", "--type=tag"):
                return "`git hash-object -t commit|tag` mints a commit without running hooks"
    # a stash entry is a commit made without hooks: moving a branch to it or publishing it
    # turns it into history that never passed pre-commit (ADV-11598-68)
    if sub_l in ("push", "reset", "branch", "merge", "cherry-pick", "rebase", "tag",
                 "update-ref", "checkout", "switch", "worktree") and any(
            "stash@{" in a.value or "refs/stash" in a.value or _is_stash_rev(a.value)
            for a in args):
        if sub_l not in ("checkout", "switch") or any(
                a.value in ("-b", "-B", "-c", "-C", "--detach", "--orphan") for a in args):
            return f"`git {sub_l}` moves a branch to (or publishes) a stash commit, which skipped hooks"
    if sub_l == "stash" and args and args[0].value in ("create", "store"):
        return f"`git stash {args[0].value}` mints/records a commit without running hooks"

    # rule 8 — aliases and external subcommands
    is_builtin = sub_l in _BUILTINS
    if not is_builtin:
        rc, value = ctx.lookup(repo_dir, sub)
        if rc == 0 and value:
            r = _judge_alias_value(value, [a.value for a in args], ctx, depth)
            return f"alias `git {sub}` = `{value}` → {r}" if r else None
        if rc != 1:
            return f"could not resolve whether `git {sub}` is an alias (git rc {rc})"
        # rc 1: no alias — an external command (git-lfs, ...): only generic rules below

    # argument roles: which tokens are option ARGUMENTS (never read as flags)
    is_arg = [False] * len(args)
    after_dd = False
    if sub_l == "commit":
        i = 0
        while i < len(args):
            v = args[i].value
            if v == "--":
                after_dd = True
                for j in range(i, len(args)):
                    is_arg[j] = True
                break
            if v.startswith("--"):
                if v.split("=", 1)[0] in _COMMIT_REQ_LONG and "=" not in v:
                    if i + 1 < len(args):
                        is_arg[i + 1] = True
                    i += 2
                    continue
                i += 1
                continue
            if v.startswith("-") and len(v) > 1:
                for ci, ch in enumerate(v[1:], start=1):
                    if ch in _COMMIT_REQ_SHORT:
                        if ci == len(v) - 1 and i + 1 < len(args):
                            is_arg[i + 1] = True
                            i += 1
                        break
                    if ch in _COMMIT_OPT_SHORT:
                        break  # optional argument: attached text only
                    if ch == "n" and not args[i].unexpanded:
                        return "`git commit -n` (--no-verify) skips git hooks"
                i += 1
                continue
            i += 1
    elif sub_l in _MSG_REQ_SHORT:
        shorts = _MSG_REQ_SHORT[sub_l]
        for i, a in enumerate(args):
            v = a.value
            if is_arg[i]:
                continue
            if v == "--":
                for j in range(i, len(args)):
                    is_arg[j] = True
                break
            if (v in _MSG_REQ_LONG) or (len(v) == 2 and v[0] == "-" and v[1] in shorts):
                if i + 1 < len(args):
                    is_arg[i + 1] = True
    else:
        for i, a in enumerate(args):
            if a.value == "--":
                for j in range(i + 1, len(args)):
                    is_arg[j] = True
                break

    hook_relevant = sub_l in _HOOK_RELEVANT or not is_builtin
    for i, a in enumerate(args):
        if is_arg[i]:
            continue
        v = a.value
        # rule 1
        if _is_no_verify(v):
            return f"`{v}` skips git hooks"
        if hook_relevant:
            # rule 3 — unexpanded shell syntax could build --no-verify / -n
            if a.unexpanded or a.brace:
                return (f"`git {sub}` argument `{a.raw}` is built by shell expansion, so it "
                        "could be a hook-skip flag; pass the literal value")
            if a.glob and _dir_has_dash_entry(repo_dir):
                return (f"`git {sub}` glob `{a.raw}` could expand to a file named like a flag "
                        "(the directory has an entry starting with '-'); use `--` or a literal")

    # rule 4 — clone/init per-subcommand config
    if sub_l in ("clone", "init", "submodule"):
        vals = [a.value for a in args]
        for i, v in enumerate(vals):
            kv = None
            if v in ("-c", "--config") and i + 1 < len(vals):
                kv = vals[i + 1]
            elif v.startswith("--config="):
                kv = v.split("=", 1)[1]
            elif v.startswith("-c") and len(v) > 2:
                kv = v[2:]
            if kv is not None:
                key, _, val = kv.partition("=")
                r = _config_key_bad(key, val, ctx, depth)
                if r:
                    return f"`git {sub} --config` {r}"

    # rule 6 — persistent config writes
    if sub_l == "config":
        return _judge_config(args, ctx, depth)
    return None


_CONFIG_READ = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color",
                "--get-colorbool", "--list", "-l", "--show-origin", "--show-scope", "--name-only"}
_CONFIG_SCOPE_WITH_ARG = {"--file", "-f", "--blob", "--type", "--default", "--value",
                          "--comment", "--url"}
_CONFIG_WRITE_MODES = {"--add", "--unset", "--unset-all", "--replace-all", "--remove-section",
                       "--rename-section", "--edit", "-e", "--fixed-value", "--append", "--all"}


def _judge_config(args: List[Tok], ctx: _Ctx, depth: int) -> Optional[str]:
    vals = [a.value for a in args]
    verb = None
    if vals and vals[0] in ("get", "list"):
        return None
    if vals and vals[0] in ("set", "unset", "rename-section", "remove-section", "edit"):
        verb, vals = vals[0], vals[1:]
    if verb is None and any(v.split("=", 1)[0] in _CONFIG_READ for v in vals) and not any(
            v in _CONFIG_WRITE_MODES for v in vals):
        return None
    if verb == "edit" or "--edit" in vals or "-e" in vals:
        return "`git config --edit` can rewrite hooksPath/includes/aliases"
    section_op = verb in ("rename-section", "remove-section") or any(
        v in ("--rename-section", "--remove-section") for v in vals)
    positional: List[str] = []
    i = 0
    while i < len(vals):
        v = vals[i]
        if v.startswith("-"):
            if v in _CONFIG_SCOPE_WITH_ARG:
                i += 2
                continue
            i += 1
            continue
        positional.append(v)
        i += 1
    if not positional:
        return None
    key = positional[0]
    if section_op:
        s = key.lower()
        if s == "core" or s.startswith("include") or s == "alias" or s.startswith("alias."):
            return f"`git config` section change to `{key}` can disable hooks or redefine aliases"
        return None
    k = key.lower()
    if k == "core" or k.startswith("core.hookspath"):
        return f"`git config` writes {key}"
    if k.startswith("include.") or k.startswith("includeif."):
        return f"`git config` writes {key}, which can load a config that disables hooks"
    if k.startswith("alias."):
        return f"`git config` writes {key} (aliases can hide hook-skip flags)"
    if _CMD_CONFIG_KEYS.match(k) and len(positional) > 1:
        # `git config core.editor 'git push --no-verify #'` (ADV-11598-84)
        r = _command_value_bad(positional[1], ctx, depth)
        if r:
            return f"`git config` sets {key} to a command that {r}"
    return None


def find_bypass(command: str, cwd: Optional[str] = None, *,
                alias_lookup: Optional[_AliasLookup] = None) -> Optional[str]:
    """Return why `command` would skip git hooks, or None. Raises nothing it can avoid; a
    consumer must still treat an exception as a refusal (fail closed)."""
    if not command or not command.strip():
        return None
    ctx = _Ctx(cwd or os.getcwd(), None, alias_lookup or _default_alias_lookup)
    return _scan(command, ctx, 0)


if __name__ == "__main__":  # manual probe: git-hook-bypass.py '<command>'
    import sys
    r = find_bypass(" ".join(sys.argv[1:]))
    print(r or "ok")
    sys.exit(1 if r else 0)
