#!/usr/bin/env python3
"""Session-store guard: one harness-agnostic policy, many thin adapters.

Agent harnesses keep per-project memory and full session transcripts (prompts plus tool output) on
the host. Every agent runs as the same OS user, so nothing but this policy stops one project's
agent from reading, or writing into, another project's store. Operator directive 2026-12-17:
protect against inadvertent leakage and nosy agents, without roadblocks for legitimate cross-repo
work; build it into the fleet, not only Claude.

Consumers (each loads THIS file from ~/.steadfaste-fleet/scripts/lib/ and fails closed):
  - ops/install/harnesses/claude-code/session-store-hook.py   (Claude Code PreToolUse hook)
  - plugins/governance-enforcer/__init__.py                    (Hermes pre_tool_call)
  - ops/scripts/manage/fleet-session-access.py                 (operator grant CLI)

Contract: find_cross_access(...) returns None (allowed) or a reason string (refuse).

Stores (STORES below is the single table):
  claude   ~/.claude/projects/<slug>/...   per project; a project is its own slug only
  codex, hermes, pi, opencode              protected wholesale (no per-project split is known); the
                                           host's own harness may use its own store

Allowed without a grant: the caller's own project (Claude: the parent of the hook payload's
transcript_path, plus the slugs of cwd and of the git common-dir root, so worktrees and sessions
that cd keep their own memory and tool-results), the caller's own harness store, listing the
store root without recursion. Everything else needs a grant: a time-boxed, requester-bound entry
in ~/.steadfaste-fleet/state/session-grants.json that only the operator CLI writes. Every refusal
and every grant-backed access is appended to ~/.steadfaste-fleet/state/session-access.log.

Writes: an agent may write only its OWN project's store. Writing into another project's memory
plants instructions that harness loads as trusted context, which is worse than reading. The
grants file and access log are never writable by a typed write tool.

Residuals (a lane guard, NOT a security boundary — same uid can always run a program):
  r1  a script or interpreter that builds the path at run time (python -c, a saved script) is not
      seen; only typed tool arguments and shell command text are judged.
  r2  harnesses without a pre-tool hook (codex, pi, opencode, copilot, cursor, kilo, docker-agent)
      are not enforced; the doctor reports them and AGENTS.md covers them by instruction.
  r3  the operator CLI's TTY/env check is advisory: `script -q /dev/null ...` plus `env -u` defeat
      it. The detector refuses command text naming the grants file or the CLI's grant/revoke
      (substring match, defeated by indirection).
  r4  fleet-context MCP session_search/session_list/session_restore and Hermes session_search read
      across sessions server-side and are NOT judged here (follow-up task).
  r6  metadata-only commands (du, df, ls, tree, stat, find/fd without -exec) are not judged: they
      show names and sizes of another project's files, never their content.
  r5  Hermes terminal cwd is not in the call; relative paths after an earlier cd are covered only
      by the store fingerprint (_FINGERPRINT), not by cwd resolution.
  r7  text that is only data is not read as paths: a heredoc body that is the stdin of cat/tee
      or of a git/gh message command, and the -m/--message/--body/--title values of those git/gh
      commands (_data_heredoc_spans, _message_words). A script written this way and run later
      is r1. The store fingerprint still runs on the whole command text, so a data body that
      names another project's store path is still refused.
"""
from __future__ import annotations

import glob as _glob
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Iterable, Optional

HOME = Path(os.environ.get("HOME") or Path.home())
STATE = HOME / ".steadfaste-fleet" / "state"
GRANTS = STATE / "session-grants.json"
ACCESS_LOG = STATE / "session-access.log"

# name -> (root, harness that owns it, per_project)
STORES = {
    "claude": (HOME / ".claude" / "projects", "claude", True),
    "codex": (HOME / ".codex" / "sessions", "codex", False),
    "hermes-sessions": (HOME / ".hermes" / "sessions", "hermes", False),
    "hermes-memories": (HOME / ".hermes" / "memories", "hermes", False),
    "pi": (HOME / ".pi" / "agent" / "sessions", "pi", False),
    "opencode": (HOME / ".local" / "share" / "opencode", "opencode", False),
}

# Store fingerprint for text that cannot be resolved to a path (unknown $VAR, relative path after a
# cd the harness does not report). Coarse on purpose: refuse unless the slug named is the caller's.
_FINGERPRINT = re.compile(
    r"\.claude/projects/([^/\s'\"`;|&)]+)|\.codex/sessions|\.hermes/(?:sessions|memories)"
    r"|\.pi/agent/sessions|\.local/share/opencode", re.IGNORECASE)

READ_TOOLS = {"Read", "read_file", "NotebookRead", "Grep", "Glob", "search_files"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "patch"}
SHELL_TOOLS = {"Bash", "terminal"}
RECURSIVE_CMDS = {"rg", "ag", "ack", "grep", "egrep", "fgrep", "find", "fd", "ls", "tree", "du",
                  "locate", "mdfind", "git"}
_PATH_KEYS = ("file_path", "path", "notebook_path", "paths", "directory", "dir")
_PATTERN_KEYS = ("pattern", "glob", "include")
MAX_GLOB = 200
METADATA_CMDS = {"du", "df", "ls", "tree", "stat", "locate", "mdfind", "find", "fd", "wc"}
SINGLE_PATH_CMDS = {"cat", "head", "tail", "less", "more", "wc", "file", "stat", "echo", "printf",
                    "ls", "pwd", "test", "[", "cd", "mkdir", "touch", "source", "open", "realpath",
                    "dirname", "basename", "readlink", "export", "true", "false", ":"}


def slug(path: str) -> str:
    """Claude Code's project directory name: every non-alphanumeric character becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _real(p: str) -> str:
    try:
        return os.path.realpath(os.path.expanduser(p))
    except Exception:  # noqa: BLE001
        return p


def _fold(p: str) -> str:
    return p.casefold()  # macOS volumes are case-insensitive: ~/.CLAUDE/projects is the same dir


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def _git_common_root(cwd: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-common-dir"],
                             capture_output=True, text=True, timeout=3)
        if out.returncode != 0:
            return None
        common = Path(cwd, out.stdout.strip()).resolve()
        return str(common.parent) if common.name == ".git" else None
    except Exception:  # noqa: BLE001
        return None


def own_projects(cwd: str, transcript_path: str = "") -> set:
    """Slugs (case-folded) that are the caller's own project."""
    own = set()
    root = _fold(_real(str(STORES["claude"][0])))
    if transcript_path:
        tp = Path(_real(transcript_path))
        if _fold(str(tp.parent.parent)) == root:
            own.add(_fold(tp.parent.name))
    if cwd:
        rc = _real(cwd)
        own.add(_fold(slug(rc)))
        own.add(_fold(slug(cwd)))
        common = _git_common_root(rc)
        if common:
            own.add(_fold(slug(common)))
    return own


# ── grants (written only by the operator CLI) ───────────────────────────────────────────────────
def load_grants(now: Optional[float] = None) -> list:
    now = time.time() if now is None else now
    try:
        data = json.loads(GRANTS.read_text())
    except (OSError, ValueError):
        return []
    return [g for g in data if isinstance(g, dict) and float(g.get("expires", 0)) > now]


def granted(target: str, requester: str, now: Optional[float] = None) -> bool:
    for g in load_grants(now):
        if _fold(str(g.get("target"))) == _fold(target) and \
                _fold(str(g.get("requester"))) in ("*", _fold(requester)):
            return True
    return False


def _log(event: dict) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        event = {"ts": time.time(), **event}
        with open(ACCESS_LOG, "a") as fh:
            fh.write(json.dumps(event) + "\n")
    except Exception:  # noqa: BLE001 — logging must never change the decision
        pass


# ── path extraction ─────────────────────────────────────────────────────────────────────────────
def _expand(tok: str, cwd: str) -> list:
    """Resolve one token to concrete, case-folded absolute paths ([] when it is not a path)."""
    tok = tok.strip("'\"")
    tok = tok.replace("${HOME}", str(HOME)).replace("$HOME", str(HOME))
    if tok.startswith("~"):
        tok = str(HOME) + tok[1:] if tok[:2] in ("~/", "~") or tok == "~" else tok
    if not tok or tok.startswith("-") or "$" in tok or "`" in tok:
        return []
    if not tok.startswith("/"):
        tok = os.path.join(cwd or os.getcwd(), tok)
    if any(c in tok for c in "*?["):
        hits = []
        for i, m in enumerate(_glob.iglob(tok)):
            if i >= MAX_GLOB:
                break
            hits.append(m)
        # a glob can match nothing yet its fixed prefix still names a store: judge the prefix too
        pre = re.split(r"[*?\[]", tok, 1)[0]
        hits.append(pre.rstrip("/") or "/")
        return [_fold(_real(h)) for h in hits]
    return [_fold(_real(tok))]


def _words(command: str):
    """Shell words with ; | & && || split off even when written attached (`a; rg x ~`)."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return command.split()


def metadata_only(command: str) -> bool:
    """True when every segment is a metadata command (du, ls, find -name ...) with no content hook:
    such a command shows names and sizes, so the store-name fingerprint need not refuse it."""
    segs, cur = [], []
    for w in _words(command):
        if w and set(w) <= set(";&|"):
            segs.append(cur)
            cur = []
        else:
            cur.append(w)
    segs.append(cur)
    segs = [x for x in segs if x]
    return bool(segs) and all(
        os.path.basename(x[0]) in METADATA_CMDS and not any(
            re.match(r"-(exec|execdir|ok|okdir|fprint\w*|fls|x|X)$|--exec", w) for w in x)
        for x in segs)


# ── text that is only data: heredoc bodies and commit/PR message text ─────────────────────────
_STDIN_IS_DATA = {"cat", "tee"}          # copy stdin to a file or stdout, never run or open it
_GIT_MESSAGE_SUBCMDS = {"commit", "tag", "notes", "merge", "stash"}
_GH_MESSAGE_SUBCMDS = {"pr", "issue", "release", "gist", "api"}
_MESSAGE_FLAGS = {"git": ("-m", "--message"), "gh": ("-b", "--body", "-t", "--title")}
# Words that open a compound command or change what a command name runs. The scanner does not
# model them, so their presence means nothing in the command is treated as data.
_NOT_MODELLED_FIRST = {"{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
                       "for", "foreach", "repeat", "end", "case", "esac", "select", "coproc",
                       "function", "!", "time", "[[", "alias", "unalias", "eval", "exec", "source",
                       ".", "hash", "enable", "builtin", "command", "trap"}
_NOT_MODELLED_ANYWHERE = {"{", "}", "do", "then", "else"}
_HEREDOC_DELIM = re.compile(
    r"""(?:'([^'\n]+)'|"([^"\n$`\\]+)"|(\\?)([A-Za-z0-9_.-]+))(?=[\s;&|<>)]|$)""")


def _message_command(words) -> str:
    """'git' or 'gh' when the simple command `words` is one whose stdin and -m/--body values are
    message text (git commit/tag/notes/merge/stash, gh pr/issue/release/gist/api); else ''."""
    if len(words) < 2:
        return ""
    if words[0] == "gh":
        return "gh" if words[1] in _GH_MESSAGE_SUBCMDS else ""
    if words[0] != "git":
        return ""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "-c" or words[i].startswith("--exec-path"):
            return ""                    # command-valued config: not a plain message command
        i += 2 if words[i] == "-C" else 1
    return "git" if i < len(words) and words[i] in _GIT_MESSAGE_SUBCMDS else ""


def _message_words(seg, one_line: bool) -> set:
    """Indexes of the words in `seg` that are message text of a git/gh message command. Only for
    a command with no unquoted newline: a segment is not split on newlines, so on a multi-line
    command a flag of a LATER command (`gh pr view 5` newline `rg foo -b /`) must not be skipped."""
    kind = _message_command(seg) if one_line else ""
    skip = set()
    for i, w in enumerate(seg):
        for flag in _MESSAGE_FLAGS.get(kind, ()):
            if w == flag and i + 1 < len(seg):
                skip.add(i + 1)
            elif flag.startswith("--") and w.startswith(flag + "="):
                skip.add(i)
    # a value with $ or a backtick may hold a command substitution the shell runs: keep judging it
    return {i for i in skip if "$" not in seg[i] and "`" not in seg[i]}


def _data_heredoc_spans(command: str) -> list:
    """(start, end) of every heredoc body (with its terminator line) that is provably data.

    A body is data only when its heredoc is the stdin of `cat`/`tee` or of a git/gh message
    command, written as the first word of its simple command at the top level, with no pipe after
    it on that line; or of `cat` inside "$( )" that is an argument of a git/gh message command
    (the `git commit -m "$(cat <<'EOF' ...)"` idiom). The delimiter must be quoted, or the body
    free of $, backtick and backslash, so nothing in it is expanded. A heredoc fed to anything
    else (bash, python3, xargs, a loop, a subshell, a pipe to a shell) is not data and stays
    judged. Fails closed: on any construct this scanner does not model (backticks, $'..', a
    comment, a subshell, `{ }` group, loop, conditional or function, alias/eval/source,
    arithmetic, an escaped newline, an unterminated quote or heredoc) NOTHING is data and the
    whole command is judged as before."""
    if "<<" not in command:
        return []
    n, i = len(command), 0
    spans, pending = [], []
    ctx = []            # open '"' and '$(' — innermost last
    frames = [[]]       # words of the simple command being read: top level, then one per '$('
    cur = [None]        # the word being read in each frame (None between words)
    bad = []            # set when a word the scanner does not model was read

    def add(text):
        cur[-1] = (cur[-1] or "") + text

    def end_word():
        if cur[-1] is not None:
            if cur[-1] in _NOT_MODELLED_ANYWHERE or (
                    not frames[-1] and cur[-1] in _NOT_MODELLED_FIRST):
                bad.append(cur[-1])
            frames[-1].append(cur[-1])
            cur[-1] = None

    while i < n:
        c = command[i]
        nxt = command[i + 1:i + 2]
        if bad or c == "`" or (c == "$" and nxt and nxt in "{['"):
            return []                # backticks, ${..}, $[..], $'..': not modelled (bodies and
        if c == "\\":                # '..' text never reach this line)
            if nxt == "\n":
                return []                              # line continuation: not modelled
            add(nxt)
            i += 2
            continue
        if ctx and ctx[-1] == '"':
            if c == '"':
                ctx.pop()
            elif c == "$" and nxt == "(":
                if command[i + 2:i + 3] == "(":
                    return []
                ctx.append("$(")
                frames.append([])
                cur.append(None)
                i += 1
            elif c == "\n" and pending:
                return []
            else:
                add(c)
            i += 1
            continue
        if c == "'":
            j = command.find("'", i + 1)
            if j < 0 or (pending and "\n" in command[i:j]):
                return []
            add(command[i + 1:j])
            i = j + 1
        elif c == '"' or (c == "$" and nxt == '"'):
            ctx.append('"')
            add("")
            i += 1 if c == '"' else 2
        elif c == "$" and nxt == "(":
            if command[i + 2:i + 3] == "(":
                return []
            ctx.append("$(")
            frames.append([])
            cur.append(None)
            i += 2
        elif c == "(":
            return []
        elif c == ")":
            if not ctx or ctx[-1] != "$(" or pending:
                return []
            ctx.pop()
            frames.pop()
            cur.pop()
            add("$()")
            i += 1
        elif c == "#" and cur[-1] is None:
            return []
        elif c in " \t":
            end_word()
            i += 1
        elif c == "\n":
            end_word()
            frames[-1] = []
            pos = i + 1
            for h in pending:
                start = pos
                while True:
                    if pos >= n:
                        return []                      # no terminator line
                    end = command.find("\n", pos)
                    end = n if end < 0 else end
                    line = command[pos:end]
                    if (line.lstrip("\t") if h["strip"] else line) == h["delim"]:
                        break
                    if not h["quoted"] and line.endswith("\\"):
                        return []                      # the shell joins this line with the next
                    pos = end + 1
                body = command[start:pos]
                if h["ok"] and (h["quoted"] or not re.search(r"[$`\\]", body)):
                    spans.append((start, end))
                pos = end + 1
            if pending:
                pending = []
                i = min(pos, n)
            else:
                i += 1
        elif c in ";&|":
            if c == "&" and (command[i - 1:i] in "<>" and i > 0 or nxt == ">"):
                add(c)                                 # part of a redirection (>&2, &>file)
                i += 1
                continue
            end_word()
            j = i
            while j < n and command[j] in ";&|":
                j += 1
            if command[i:j] in ("|", "|&"):
                for h in pending:
                    if h["depth"] == len(frames):
                        h["ok"] = False                # the body is piped into another command
            frames[-1] = []
            i = j
        elif command.startswith("<<<", i):
            add("<<<")
            i += 3
        elif command.startswith("<<", i):
            attached = cur[-1] is not None            # `2<<EOF`: not the command's stdin
            end_word()
            j = i + 2
            strip = command[j:j + 1] == "-"
            j += 1 if strip else 0
            while command[j:j + 1] in (" ", "\t") and j < n:
                j += 1
            m = _HEREDOC_DELIM.match(command, j)
            if not m:
                return []
            words = frames[-1]
            if attached or not words:
                ok = False
            elif not ctx:
                ok = words[0] in _STDIN_IS_DATA or bool(_message_command(words))
            elif ctx == ['"', "$("]:
                ok = words[0] == "cat" and bool(_message_command(frames[0]))
            else:
                ok = False
            pending.append({"delim": m.group(1) or m.group(2) or m.group(4), "strip": strip,
                            "quoted": m.group(4) is None or bool(m.group(3)), "ok": ok,
                            "depth": len(frames)})
            i = m.end()
        else:
            add(c)
            i += 1
    end_word()
    if pending or ctx or bad:
        return []
    return spans


def _without_data_heredocs(command: str) -> str:
    for start, end in reversed(_data_heredoc_spans(command)):
        command = command[:start] + command[end:]
    return command


def shell_paths(command: str, cwd: str):
    """Yield (path, recursive_scan) for each path-like word, following simple `cd` and pipelines."""
    cur = cwd
    recursive = False
    text = _without_data_heredocs(command).strip()
    words = _words(text)
    one_line = text.count("\n") == sum(w.count("\n") for w in words)   # newlines only in quotes
    segment_words: list = []
    segments = []
    for w in words:
        if w and set(w) <= set(";&|"):
            segments.append(segment_words)
            segment_words = []
            continue
        segment_words.append(w)
    segments.append(segment_words)
    for seg in segments:
        if not seg:
            continue
        head = os.path.basename(seg[0])
        # Wrappers (timeout 30 rg, time grep -r, nice find, sudo, xargs rg, env X=1 rg ...): judge
        # the first recursive-capable command word anywhere in the segment, not just seg[0].
        names = {"rg", "ag", "ack", "find", "fd", "tree", "du", "locate", "grep", "egrep",
                 "fgrep", "ls"}
        at = next((i for i, w in enumerate(seg) if os.path.basename(w) in names), None)
        cmd = os.path.basename(seg[at]) if at is not None else head
        flags = " ".join(w for w in seg[(at or 0) + 1:] if w.startswith("-"))
        recursive = cmd in {"rg", "ag", "ack", "find", "fd", "tree", "du", "locate"} or \
            (cmd in {"grep", "egrep", "fgrep"} and re.search(r"-[A-Za-z]*[rR]|--recursive", flags)
             is not None) or (cmd == "ls" and re.search(r"-[A-Za-z]*R", flags) is not None)
        paths = []
        message = _message_words(seg, one_line)  # -m/--body values of git/gh are message text, not paths
        for n, s in enumerate(seg[1:], 1):
            if n in message:
                continue
            for piece in re.split(r"[=:,]", s) if not s.startswith("/") and "~" not in s else [s]:
                paths.extend(_expand(piece, cur))
        if head == "cd" and len(seg) > 1:
            nxt = _expand(seg[1], cur)
            if nxt:
                cur = nxt[0]
            continue
        # Metadata-only commands (disk usage, listings, name search) read no file content, so
        # they cannot leak a transcript or memory; operators and ops agents need them over big
        # trees (du ~, ls -R, find ~ -name x). A content hook (find -exec, fd -x) puts it back.
        if cmd in METADATA_CMDS and not (cmd in ("find", "fd") and any(
                re.match(r"-(exec|execdir|ok|okdir|fprint\w*|fls|x|X)$|--exec", w) for w in seg)):
            continue
        if recursive and not paths:
            paths = [_fold(_real(cur))]  # `rg foo` scans the cwd
        # Default-deny for ancestors: any command not known to touch one path at a time is treated
        # as descending (tar, cp -r, rsync, zip, scp, cpio ... — a list of bad commands never ends).
        descends = recursive or cmd not in SINGLE_PATH_CMDS
        for p in paths:
            yield p, descends


# ── decision ────────────────────────────────────────────────────────────────────────────────────
def _grant_cmd(target: str, requester: str) -> str:
    return (f"python3 ~/.steadfaste-fleet/scripts/manage/fleet-session-access.py grant "
            f"--target={target} --requester={requester} --for 1h --reason '<why>'")


def _judge_path(p: str, recursive: bool, write: bool, harness: str, own: set,
                requester: str, now: Optional[float]) -> Optional[str]:
    for name, (root, owner, per_project) in STORES.items():
        r = _fold(_real(str(root)))
        if _under(p, r):
            if per_project:
                rel = p[len(r):].lstrip("/")
                comp = rel.split("/", 1)[0]
                if not comp:  # the store root itself
                    if recursive or write:
                        return f"recursive scan or write of the {name} store root"
                    continue  # listing project names is allowed
                if comp in own:
                    continue
                if not write and granted(comp, requester, now):
                    _log({"decision": "grant", "store": name, "target": comp,
                          "requester": requester})
                    continue
                return (f"{'writing into' if write else 'reading'} another project's {name} store "
                        f"({comp}) — {_grant_cmd(comp, requester)} (operator runs it)")
            if owner == harness:
                continue
            if not write and granted(name, requester, now):
                _log({"decision": "grant", "store": name, "requester": requester})
                continue
            return (f"the {name} store belongs to the {owner} harness — "
                    f"{_grant_cmd(name, requester)} (operator runs it)")
        if recursive and _under(r, p) and p != r:
            return (f"a recursive scan from {p} would descend into the {name} store — "
                    "narrow the path to your own repo")
    gp = _fold(_real(str(GRANTS)))
    lp = _fold(_real(str(ACCESS_LOG)))
    if write and (p == gp or p == lp):
        return "the grants file and access log are operator-only"
    return None


def find_cross_access(tool_name: str, tool_input: dict, cwd: str = "", harness: str = "claude",
                      transcript_path: str = "", now: Optional[float] = None) -> Optional[str]:
    """Reason to refuse this tool call, or None. May raise: callers must fail closed."""
    tool_input = tool_input or {}
    cwd = cwd or os.getcwd()
    write = tool_name in WRITE_TOOLS
    if not (write or tool_name in READ_TOOLS or tool_name in SHELL_TOOLS):
        return None
    own = own_projects(cwd, transcript_path)
    requester = (sorted(own)[0] if own and harness == "claude" else harness)
    if harness == "claude" and transcript_path:
        requester = _fold(Path(_real(transcript_path)).parent.name) or requester
    cands: list = []
    if tool_name in SHELL_TOOLS:
        command = str(tool_input.get("command") or tool_input.get("cmd") or "")
        if not command:
            return None
        if re.search(r"session-grants\.json|session-access\.log", command) or re.search(
                r"fleet-session-access[^\n;|&]*\b(grant|revoke)\b", command):
            return "the grants file and the grant CLI are operator-only"
        for p, rec in shell_paths(command, cwd):
            cands.append((p, rec))
        # Always run the fingerprint (a mixed command with one resolvable token must not skip
        # it); a match is accounted for when it is own/granted or a resolved path already judged it.
        resolved_comps, resolved_roots = set(), set()
        for p, _ in cands:
            for name, (r, _, per) in STORES.items():
                rr = _fold(_real(str(r)))
                if _under(p, rr):
                    resolved_roots.add(name)
                    if per:
                        resolved_comps.add(p[len(rr):].lstrip("/").split("/", 1)[0])
        for m in ([] if metadata_only(command) else _FINGERPRINT.finditer(command)):  # backstop (r5)
            seg = m.group(1)
            if seg is not None:
                ok = _fold(seg) in own or _fold(seg) in resolved_comps or granted(seg, requester, now)
            else:
                hit = m.group(0).lower()
                ok = any(h == harness and _fold(str(r)).endswith(hit.lstrip("/"))
                         for r, h, _ in STORES.values()) or any(
                    _fold(str(STORES[n][0])).endswith(hit.lstrip("/")) for n in resolved_roots)
            if not ok:
                return (f"command names a session store ({m.group(0)}) that is not the "
                        "caller's own — use the exact path of your own project, or the "
                        f"operator grants access: {_grant_cmd(seg or 'STORE', requester)}")
        write = False
    else:
        for k in _PATH_KEYS:
            v = tool_input.get(k)
            for item in (v if isinstance(v, list) else [v]):
                if item:
                    cands.extend((p, False) for p in _expand(str(item), cwd))
        scanning = tool_name in ("Grep", "Glob", "search_files")
        if scanning:
            has_path = bool(cands)
            if not has_path:
                cands = [(_fold(_real(cwd)), True)]
            for k in _PATTERN_KEYS:
                pat = tool_input.get(k)
                if pat and isinstance(pat, str) and pat.startswith(("/", "~")):
                    cands.extend((p, True) for p in _expand(pat, cwd))
            cands = [(p, True) for p, _ in cands]
    for p, rec in cands:
        why = _judge_path(p, rec, write, harness, own, requester, now)
        if why:
            _log({"decision": "refuse", "tool": tool_name, "harness": harness,
                  "requester": requester, "path": p, "why": why[:200]})
            return why
    return None


def coarse_fallback(tool_name: str, tool_input: dict) -> Optional[str]:
    """Used by adapters when this module cannot load or raises: refuse on a store fingerprint."""
    blob = json.dumps(tool_input or {}, default=str)
    if _FINGERPRINT.search(blob) or re.search(r"session-grants\.json|fleet-session-access", blob):
        return "names a session store and the precise guard failed"
    return None
