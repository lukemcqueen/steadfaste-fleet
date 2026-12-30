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
  r2  harnesses without a pre-tool hook (codex, pi, opencode, copilot, cursor, docker-agent)
      are not enforced; the doctor reports them and AGENTS.md covers them by instruction.
  r3  the operator CLI's TTY/env check is advisory: `script -q /dev/null ...` plus `env -u` defeat
      it. The detector refuses command text naming the grants file or the CLI's grant/revoke
      (substring match, defeated by indirection).
  r4  fleet-context MCP session_search/session_list/session_restore and Hermes session_search read
      across sessions server-side and are NOT judged here (follow-up task).
  r5  Hermes terminal cwd is not in the call: relative paths are resolved from the directory the
      call reports, and the store fingerprint (_FINGERPRINT) backs that up.
  r6  metadata-only commands (du, df, ls, tree, stat, find/fd without -exec) are not judged by the
      fingerprint: they show names and sizes of another project's files, never their content.
  r7  shell text is parsed and evaluated, not pattern-matched. Text a command only stores or prints
      (heredoc bodies, commit messages, echo arguments) is not a path. A variable or the working
      directory holds EVERY value it may have at that point: an old value is dropped only when the
      new assignment surely ran; a loop is followed for four rounds. A file list written and read
      back inside one command is followed; a script or list saved by one call and used by a later one is r1. The fingerprint still runs
      on the whole text, so a body naming another project's store path is refused.
  r8  a command over a limit (MAX_WORK, MAX_PATHS, MAX_DEPTH, MAX_DIRS, MAX_WALK,
      MAX_SECONDS) is refused, as is one the
      evaluator fails on: this module never lets a command through because it could not judge it.
  r9  program text (python -c, a heredoc fed to node, ...) is judged by its string literals: a call
      that walks or copies next to a literal naming an ancestor. A path assembled any other way is
      r1; a program that walks one folder and mentions "/" or "~" elsewhere may be refused.
  r10 for commands the guard does not know, NAME=/ and --opt=/ are read as a URL or install prefix,
      host:path as another machine, and a glob that matches nothing on disk as nothing.
"""
from __future__ import annotations

import ast
import json
import os
import pwd
import re
import subprocess
import time
import warnings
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
_PATH_KEYS = ("file_path", "path", "notebook_path", "paths", "directory", "dir")
_PATTERN_KEYS = ("pattern", "glob", "include")
METADATA_CMDS = {"du", "df", "ls", "tree", "stat", "locate", "mdfind", "find", "fd", "wc"}
SINGLE_PATH_CMDS = {"cat", "head", "tail", "less", "more", "wc", "file", "stat", "echo", "printf",
                    "ls", "pwd", "test", "[", "cd", "mkdir", "touch", "source", "open", "realpath",
                    "dirname", "basename", "readlink", "export", "true", "false", ":"}


def slug(path: str) -> str:
    """Claude Code's project directory name: every non-alphanumeric character becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


_DATA_VOLUME = "/system/volumes/data"


def _real(p: str) -> str:
    try:
        real = os.path.realpath(os.path.expanduser(p))
    except Exception:  # noqa: BLE001
        return p
    # macOS: the data volume is mounted there a second time, and realpath keeps that spelling
    low = real.casefold()
    if low in ("/system", "/system/volumes", _DATA_VOLUME):
        return "/" if os.path.isdir(_DATA_VOLUME) else real
    return real[len(_DATA_VOLUME):] if low.startswith(_DATA_VOLUME + "/") else real


def _fold(p: str) -> str:
    return p.casefold()  # macOS volumes are case-insensitive: ~/.CLAUDE/projects is the same dir


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def _toplevel(folder: str) -> str:
    """The top of the git checkout that holds folder, as git rev-parse --show-toplevel prints it."""
    while not os.path.exists(os.path.join(folder, ".git")):
        folder, was = os.path.dirname(folder), folder
        if folder == was:
            return _UNK
    return folder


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


# ── limits: a command that cannot be judged within them is refused, never skipped ───────────────
# The counts give the same answer on every host. MAX_SECONDS is the backstop for a slow or busy one:
# the Claude hook is cut off after 10 s, and a cut-off hook blocks nothing, so the guard must refuse
# well before that, by the wall clock. Read at call time (tests).
MAX_SECONDS = 5.0
MAX_WORK = 1_000_000   # characters parsed plus evaluation steps
MAX_PATHS = 20_000     # distinct paths
MAX_DEPTH = 60         # nesting of substitutions, groups and calls
MAX_DIRS = 64           # possible working directories
MAX_WALK = 20_000      # directory entries read to find symlinks behind a glob


class _Limit(Exception):
    """The command is too large to judge; the caller refuses it."""


class _Budget:
    __slots__ = ("work", "depth", "start")

    def __init__(self) -> None:
        self.work = self.depth = 0
        self.start = time.monotonic()

    def tick(self) -> None:
        if time.monotonic() - self.start > MAX_SECONDS:
            raise _Limit(f"more than {MAX_SECONDS:g} seconds")

    def spend(self, n: int = 1) -> None:
        self.tick()
        self.work += n
        if self.work > MAX_WORK:
            raise _Limit(f"more than {MAX_WORK} steps")

    def enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise _Limit(f"nested more than {MAX_DEPTH} deep")

    def leave(self) -> None:
        self.depth -= 1


# ── shell parser ────────────────────────────────────────────────────────────────────────────────
# Characters the shell gives a meaning only when unquoted become private-use characters while they
# are active, so a quoted '*' or '~' can never be taken for a glob or for the home directory.
_STAR, _QM, _LB, _RB, _LC, _RC, _CM, _TL = (chr(0xE000 + i) for i in range(8))
_UNK = "\ue008"    # text the guard cannot know
_MARK = "\ue009"   # "file names found under the root that follows"
_SP = "\ue00a"     # a blank inside such a root
_ARR = "\ue00b"    # between the elements of an array
_ACTIVE = str.maketrans({"*": _STAR, "?": _QM, "[": _LB, "]": _RB, "{": _LC, "}": _RC,
                         ",": _CM, "~": _TL})
_GLOB_ACTIVE = str.maketrans({"*": _STAR, "?": _QM, "[": _LB, "]": _RB})
_PLAIN = str.maketrans({_STAR: "*", _QM: "?", _LB: "[", _RB: "]", _LC: "{", _RC: "}",
                        _CM: ",", _TL: "~"})
_STRIP = {0: None, **{0xE000 + i: "?" for i in range(16)}}

_RUN = re.compile(r"[^ \t\r\n;&|()<>\\'\"`$]+")
_DQ_RUN = re.compile(r"[^\"\\$`]+")
_BODY_RUN = re.compile(r"[^\\$`]+")
_BRACE_RUN = re.compile(r"[^}\\'\"`$]+")
_BLANK = re.compile(r"(?:[ \t\r]|\\\n)+")
_WORD_AT = re.compile(r"(?:[A-Za-z]+|[!{}]|\[\[)(?=[\s;&|()<>]|$)")
_REDIR = re.compile(r"(?:\d+|\{\w+\})?(?:<<<|<<-|<<|<>|<&|>&|>>|>\||<(?!\()|>(?!\())|&>>?")
_NAME = re.compile(r"[A-Za-z_]\w*|\d|[@*#?$!-]")
_BRACE_NAME = re.compile(r"([!#=~^]*)([A-Za-z_]\w*|\d+|[@*#?$!-])(\[[^\]}]*\])?")
_ARITH = re.compile(r"[()]|[;\n'\"`]")
_ESC = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|0?[0-7]{1,3}|.)", re.S)
_ESC_CHARS = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v",
              "e": "\x1b", "E": "\x1b"}
_TERMINATORS = {"}", "done", "fi", "esac", "then", "do", "elif", "else"}


def _unescape(s: str) -> str:
    """Decode the escapes of $'..', echo -e and printf."""
    def one(m):
        e = m.group(1)
        try:
            if e[0] in "xuU" and len(e) > 1:
                c = chr(int(e[1:], 16))
            elif e[0] in "01234567":
                c = chr(int(e, 8))
            else:
                return _ESC_CHARS.get(e, e)
        except (ValueError, OverflowError):
            return "?"
        return c.translate(_STRIP)
    return _ESC.sub(one, s) if "\\" in s else s


class _Parser:
    """Recursive descent over shell text (bash and zsh). It never rejects: text it cannot place is
    skipped one character at a time, and nesting and length are bounded by the budget.

    A script is a list of (operator before, pipeline); a pipeline is a list of nodes
    (kind, ..., redirections); a word is a list of parts, see word()."""

    def __init__(self, text: str, budget: _Budget) -> None:
        self.t, self.n, self.i, self.b = text, len(text), 0, budget
        self.pending: list = []   # heredocs whose body starts at the next newline
        self.paren = 0            # open ( contexts: a ')' ends the innermost one
        self.test = False         # inside [[ ]]
        budget.spend(self.n)

    # small helpers
    def at(self, s: str) -> bool:
        return self.t.startswith(s, self.i)

    def blank(self) -> None:
        while True:
            m = _BLANK.match(self.t, self.i)
            if m:
                self.i = m.end()
            if self.i < self.n and self.t[self.i] == "#":
                j = self.t.find("\n", self.i)
                self.i = self.n if j < 0 else j
            elif not m:
                return

    def newline(self) -> None:
        self.i += 1
        todo, self.pending = self.pending, []
        for doc in todo:
            self.heredoc(doc)

    def lines(self) -> None:
        """Skip blanks, newlines and ';'."""
        while True:
            self.blank()
            if self.at("\n"):
                self.newline()
            elif self.at(";") and not self.at(";;"):
                self.i += 1
            else:
                return

    def reserved(self) -> str:
        m = _WORD_AT.match(self.t, self.i)
        return m.group(0) if m else ""

    def eat(self, *words: str) -> bool:
        self.lines()
        w = self.reserved()
        if w in words:
            self.i += len(w)
            return True
        return False

    # structure
    def script(self, stops: frozenset = frozenset()) -> list:
        self.b.enter()
        items, op = [], ";"
        while True:
            self.blank()
            if self.i >= self.n:
                break
            c = self.t[self.i]
            if c == "\n":
                self.newline()
                op = op if op in ("&&", "||") else ";"
                continue
            if c in ";|&" and not self.at("&>"):
                two = self.t[self.i:self.i + 2]
                if two in (";;", ";&", ";|"):
                    if ";;" in stops:
                        break
                    self.i += 2
                elif two in ("&&", "||"):
                    op = two
                    self.i += 2
                else:
                    op = ";"
                    self.i += 1
                continue
            if c == ")":
                if self.paren:
                    break
                self.i += 1
                continue
            w = self.reserved()
            if w in stops:
                break
            if w in _TERMINATORS:
                self.i += len(w)
                continue
            start = self.i
            items.append((op, self.pipeline()))
            op = ";"
            if self.i == start:
                self.i += 1
        self.b.leave()
        return items

    def pipeline(self) -> list:
        nodes = []
        while True:
            self.blank()
            while self.reserved() in ("!", "time", "coproc"):
                self.i += len(self.reserved())
                self.blank()
                if self.at("-p ") or self.at("-- "):
                    self.i += 2
                    self.blank()
            nodes.append(self.command())
            self.blank()
            if self.at("|") and not self.at("||"):
                self.i += 2 if self.at("|&") else 1
                while True:
                    self.blank()
                    if not self.at("\n"):
                        break
                    self.newline()
                if self.i < self.n and self.t[self.i] not in ";&|)":
                    continue
            return nodes

    def command(self) -> tuple:
        self.b.tick()
        w = self.reserved()
        if self.at("(("):
            end = self.arith_end(self.i + 2)
            if end >= 0:
                parts = self.inner(self.i + 2, end)
                self.i = end + 2
                return ("words", [parts], self.redirs())
        if self.at("("):
            self.i += 1
            return ("sub", self.parens(), self.redirs())
        if w == "{":
            self.i += 1
            body = self.script(frozenset("}"))
            self.eat("}")
            return ("group", body, self.redirs())
        if w == "[[":
            self.i += 2
            return ("words", self.test_words(), self.redirs())
        if w == "if":
            self.i += 2
            parts, has_else = [self.script(frozenset({"then", "fi"}))], False
            while self.eat("then", "elif", "else"):
                has_else = has_else or self.t[self.i - 4:self.i] == "else"
                parts.append(self.script(frozenset({"then", "elif", "else", "fi"})))
            self.eat("fi")
            return ("if", parts, has_else, self.redirs())
        if w in ("while", "until"):
            self.i += len(w)
            cond = self.script(frozenset({"do", "done"}))
            return ("while", cond, self.do_body(), self.redirs())
        if w in ("for", "select", "foreach"):
            self.i += len(w)
            return self.for_loop()
        if w == "case":
            self.i += 4
            return self.case()
        if w == "repeat":                  # zsh: repeat COUNT command | repeat COUNT; do ...; done
            self.i += 6
            self.blank()
            self.word()
            self.blank()
            body = [(";", [self.command()])] if self.i < self.n and self.t[self.i] not in "\n;" \
                else self.do_body()
            return ("while", [], body, self.redirs())
        if w == "function":
            self.i += 8
            self.blank()
            name = self.word()
            self.blank()
            if self.at("("):
                self.i = self.t.find(")", self.i) + 1 or self.n
            return self.function([name])
        return self.simple()

    def parens(self) -> list:
        """A script up to its ')'. Heredocs opened outside wait until the parenthesis is closed."""
        saved, self.pending, test, self.test = self.pending, [], self.test, False
        self.paren += 1
        body = self.script()
        self.paren -= 1
        if self.at(")"):
            self.i += 1
        self.pending, self.test = saved + self.pending, test
        return body

    def do_body(self) -> list:
        if self.eat("do"):
            body = self.script(frozenset({"done"}))
            self.eat("done")
            return body
        return [(";", self.pipeline())] if self.i < self.n else []

    def for_loop(self) -> tuple:
        self.blank()
        names, words = [], None
        if self.at("(("):
            end = self.t.find("))", self.i)
            end = self.n if end < 0 else end
            words = [self.inner(self.i + 2, end)]
            self.i = min(end + 2, self.n)
        else:
            while self.i < self.n and self.t[self.i] not in "\n;&|()<>":
                w = self.reserved()
                if w == "do":
                    break
                if w == "in":
                    self.i += 2
                    words = self.word_list("\n;&|)")
                    break
                names.append(self.word())
                self.blank()
            if words is None and self.at("("):
                self.i += 1
                words = self.word_list(")")
                self.i += 1
        return ("for", names, words, self.do_body(), self.redirs())

    def word_list(self, ends: str) -> list:
        words = []
        while True:
            self.blank()
            if self.i >= self.n or self.t[self.i] in ends:
                return words
            if self.at("\n"):
                self.newline()
                continue
            start = self.i
            words.append(self.word())
            if self.i == start:
                self.i += 1

    def test_words(self) -> list:
        words, old, self.test = [], self.test, True
        while True:
            self.blank()
            if self.i >= self.n or self.at(";"):
                break
            if self.at("]]"):
                self.i += 2
                break
            if self.at("\n"):
                self.newline()
                continue
            start = self.i
            if self.t[self.i] not in "()|&" and not (
                    self.t[self.i] in "<>" and not self.t.startswith("(", self.i + 1)):
                words.append(self.word())
            if self.i == start:
                self.i += 1
        self.test = old
        return words

    def case(self) -> tuple:
        self.blank()
        words, bodies = [self.word()], []
        self.eat("in")
        while True:
            self.lines()
            if self.i >= self.n or self.eat("esac"):
                break
            start = self.i
            if self.at("("):
                self.i += 1
            words += self.word_list(")|")
            while self.at("|"):
                self.i += 1
                words += self.word_list(")|")
            if self.at(")"):
                self.i += 1
            bodies.append(self.script(frozenset({";;", "esac"})))
            if self.at(";;&"):
                self.i += 3
            elif self.at(";;") or self.at(";&") or self.at(";|"):
                self.i += 2
            if self.i == start:
                self.i += 1
        return ("case", words, bodies, self.redirs())

    def function(self, names: list) -> tuple:
        self.lines()
        body = self.command() if self.i < self.n else ("words", [], [])
        return ("func", names, body, [])

    def simple(self) -> tuple:
        words, redirs = [], []
        while True:
            self.blank()
            if self.i >= self.n:
                break
            c = self.t[self.i]
            if self.redir(redirs):
                continue
            if c in "\n;|)&":
                break
            if c == "(":
                if words and re.compile(r"\(\s*\)").match(self.t, self.i):
                    self.i = self.t.index(")", self.i) + 1
                    return self.function(words)
                self.i += 1
                words.append([("cmd", self.parens(), False)])
                continue
            start = self.i
            words.append(self.word())
            if self.i == start:
                self.i += 1
        return ("simple", words, redirs)

    def redirs(self) -> list:
        out: list = []
        self.blank()
        while self.redir(out):
            self.blank()
        return out

    def redir(self, out: list) -> bool:
        m = _REDIR.match(self.t, self.i)
        if not m:
            return False
        self.i = m.end()
        op = m.group(0).lstrip("0123456789")
        op = op[op.index("}") + 1:] if op.startswith("{") else op
        fd = m.group(0)[:-len(op)]
        self.blank()
        if op in ("<<", "<<-"):
            start = self.i
            delim = self.word()
            raw = self.t[start:self.i]
            doc = {"op": "<<", "fd": fd, "tabs": op == "<<-", "quoted": bool(re.search(r"['\"\\]", raw)),
                   "delim": "".join(p[1] for p in delim if p[0] == "lit").translate(_PLAIN)
                   if all(p[0] == "lit" for p in delim) else raw,
                   "text": "", "parts": None, "script": None}
            self.pending.append(doc)
            out.append(doc)
        else:
            out.append({"op": op, "fd": fd, "word": self.word()})
        return True

    def heredoc(self, doc: dict) -> None:
        """Read one body. Data, except that a body whose end is in doubt is also read as commands:
        no terminator, or backslash-joined lines that spell the terminator."""
        start, joined, more, doubt, end = self.i, "", False, False, None
        while self.i < self.n:
            j = self.t.find("\n", self.i)
            j = self.n if j < 0 else j
            line = self.t[self.i:j]
            cmp = line.lstrip("\t") if doc["tabs"] else line
            begin, self.i = self.i, min(j + 1, self.n)
            if cmp.rstrip("\r") == doc["delim"] and not (more and joined):
                end = begin
                break
            if not doc["quoted"]:
                if line.endswith("\\") and (len(line) - len(line.rstrip("\\"))) % 2:
                    joined += cmp[:-1] if len(joined) <= len(doc["delim"]) else ""
                    more = True
                    continue
                doubt = doubt or bool(joined) and (joined + line) == doc["delim"]
                joined, more = "", False
        if end is None:
            end, doubt = self.n, True
        text = doc["text"] = self.t[start:end]
        self.b.spend(len(text) // 8 + 1)
        if not doc["quoted"] and ("$" in text or "`" in text):
            doc["parts"] = self.nested(text, lambda p: p.quoted(None))
        if doubt and text.strip():
            doc["script"] = self.nested(text, lambda p: p.script())

    def nested(self, text: str, how):
        self.b.enter()
        got = how(_Parser(text, self.b))
        self.b.leave()
        return got

    def inner(self, i: int, j: int) -> list:
        """Arithmetic: only the substitutions inside matter."""
        return [("arith", self.nested(self.t[i:j], lambda p: p.quoted(None)))]

    def arith_end(self, i: int) -> int:
        """Index of the )) closing an arithmetic (( opened before i, or -1 when it is a subshell."""
        depth = 2
        for m in _ARITH.finditer(self.t, i):
            c = m.group(0)
            self.b.spend()
            if c == "(":
                depth += 1
            elif c != ")":
                return -1
            elif depth == 2:
                return m.start() if self.t.startswith("))", m.start()) else -1
            else:
                depth -= 1
        return -1

    # words: parts are ("lit", text, quoted) ("var", name, op, default parts, quoted, flags, index)
    # ("cmd", script, quoted) ("psub", script) ("arith", parts) ("arr", words)
    def word(self) -> list:
        self.b.tick()
        parts: list = []
        while self.i < self.n:
            m = _RUN.match(self.t, self.i)
            if m:
                self.i = m.end()
                parts.append(("lit", m.group(0).translate(_ACTIVE), False))
                continue
            c = self.t[self.i]
            if c == "\\":
                nxt = self.t[self.i + 1:self.i + 2]
                self.i += 2
                if nxt != "\n":
                    parts.append(("lit", nxt or "\\", True))
            elif c == "'":
                j = self.t.find("'", self.i + 1)
                j = self.n if j < 0 else j
                parts.append(("lit", self.t[self.i + 1:j], True))
                self.i = j + 1
            elif c == '"':
                self.i += 1
                parts += self.quoted('"') or [("lit", "", True)]
            elif c == "`":
                parts.append(self.backtick(False))
            elif c == "$":
                parts += self.dollar(False)
            elif c in "<>" and self.t.startswith("(", self.i + 1):
                self.i += 2
                parts.append(("psub", self.parens()))
            elif c == "(" and parts and not self.test:
                last = parts[-1][1] if parts[-1][0] == "lit" else ""
                if re.compile(r"\(\s*\)").match(self.t, self.i) and not last.endswith("="):
                    break
                self.i += 1
                if last == "=" and len(parts) == 1:          # zsh =(cmd)
                    parts = [("psub", self.parens())]
                elif last.endswith("="):
                    parts.append(("arr", self.word_list(")")))
                    self.i += 1
                else:                                          # glob qualifier or extglob
                    parts += [("cmd", self.parens(), True), ("lit", _STAR, False)]
            else:
                break
        self.i = min(self.i, self.n)
        return parts

    def quoted(self, end: Optional[str]) -> list:
        """Double-quoted text up to end; end None reads a heredoc body to the end of the text."""
        parts: list = []
        run = _DQ_RUN if end else _BODY_RUN
        while self.i < self.n:
            m = run.match(self.t, self.i)
            if m:
                self.i = m.end()
                parts.append(("lit", m.group(0), True))
                continue
            c = self.t[self.i]
            if c == end:
                self.i += 1
                break
            if c == "\\":
                nxt = self.t[self.i + 1:self.i + 2]
                self.i += 2
                if nxt != "\n":
                    keep = "" if nxt and nxt in '"$`\\' else "\\"
                    parts.append(("lit", keep + nxt, True))
            elif c == "`":
                parts.append(self.backtick(True))
            else:
                parts += self.dollar(True)
        self.i = min(self.i, self.n)
        return parts

    def backtick(self, quoted: bool) -> tuple:
        j, chunks = self.i + 1, []
        while j < self.n and self.t[j] != "`":
            if self.t[j] == "\\" and j + 1 < self.n:
                nxt = self.t[j + 1]
                chunks.append(nxt if nxt in '`\\$' or (quoted and nxt == '"') else "\\" + nxt)
                j += 2
                continue
            k = j + 1                      # always moves: a backslash may be the last character
            while k < self.n and self.t[k] not in "`\\":
                k += 1
            chunks.append(self.t[j:k])
            j = k
        self.i = min(j + 1, self.n)
        return ("cmd", self.nested("".join(chunks), lambda p: p.script()), quoted)

    def dollar(self, quoted: bool) -> list:
        self.i += 1
        c = self.t[self.i:self.i + 1]
        if c == "'" and not quoted:
            m = re.compile(r"'((?:[^'\\]|\\.)*)'?", re.S).match(self.t, self.i)
            self.i = m.end()
            return [("lit", _unescape(m.group(1)), True)]
        if c == '"' and not quoted:
            self.i += 1
            return self.quoted('"') or [("lit", "", True)]
        if c == "(":
            if self.at("(("):
                end = self.arith_end(self.i + 2)
                if end >= 0:
                    parts = self.inner(self.i + 2, end)
                    self.i = end + 2
                    return parts
            self.i += 1
            return [("cmd", self.parens(), quoted)]
        if c == "[":
            end = self.t.find("]", self.i)
            if end > 0:
                parts = self.inner(self.i + 1, end)
                self.i = end + 1
                return parts
        if c == "{":
            self.i += 1
            if self.t[self.i:self.i + 1] in (" ", "\n", "\t", "|"):
                self.i += 1
                body = self.script(frozenset("}"))
                self.eat("}")
                return [("cmd", body, quoted)]
            m = _BRACE_NAME.match(self.t, self.i)
            if m:
                self.i = m.end()
            self.b.enter()
            rest = self.brace_rest(quoted)
            self.b.leave()
            if not m:
                return rest + [("lit", _UNK, quoted)]
            op = ""
            if rest and rest[0][0] == "lit":
                got = re.match(r":?[-=+?]|%%?|##?|//?|:|\^\^?|,,?|@", rest[0][1].translate(_PLAIN))
                op = got.group(0) if got else ""
                rest = [("lit", rest[0][1][len(op):], rest[0][2])] + rest[1:]
            return [("var", m.group(2), op, rest, quoted, m.group(1), m.group(3) or "")]
        m = _NAME.match(self.t, self.i)
        if not m:
            return [("lit", "$", True)]
        self.i = m.end()
        return [("var", m.group(0), "", [], quoted, "", "")]

    def brace_rest(self, quoted: bool) -> list:
        parts: list = []
        while self.i < self.n:
            m = _BRACE_RUN.match(self.t, self.i)
            if m:
                self.i = m.end()
                text = m.group(0)
                parts.append(("lit", text if quoted else text.translate(_ACTIVE), quoted))
                continue
            c = self.t[self.i]
            if c == "}":
                self.i += 1
                break
            if c == "\\":
                parts.append(("lit", self.t[self.i + 1:self.i + 2], True))
                self.i += 2
            elif c == "'" and not quoted:
                j = self.t.find("'", self.i + 1)
                j = self.n if j < 0 else j
                parts.append(("lit", self.t[self.i + 1:j], True))
                self.i = j + 1
            elif c == '"':
                self.i += 1
                parts += self.quoted('"')
            elif c == "`":
                parts.append(self.backtick(quoted))
            elif c == "$":
                parts += self.dollar(quoted)
            else:
                parts.append(("lit", c, True))
                self.i += 1
        self.i = min(self.i, self.n)
        return parts


def _runs_code(x) -> bool:
    """Whether a parsed word or redirection runs a command of its own."""
    if isinstance(x, tuple) and x and x[0] in ("cmd", "psub"):
        return True
    return isinstance(x, (list, tuple)) and any(_runs_code(y) for y in x)


def metadata_only(command: str, tree: Optional[list] = None, start: Optional[float] = None) -> bool:
    """True when every command is a metadata command (du, ls, find -name ...) with no content hook:
    it shows names and sizes, so the store-name fingerprint need not refuse it."""
    def plain(items) -> bool:
        for _, nodes in items:
            for node in nodes:
                if node[0] in ("sub", "group"):
                    if node[-1] or not plain(node[1]):
                        return False
                    continue
                if node[0] != "simple" or not node[1] or _runs_code(node[1]):
                    return False
                if any(r["op"].startswith("<<") or _runs_code(r["word"]) for r in node[2]):
                    return False
                words = ["".join(p[1] if p[0] == "lit" else _UNK for p in w).translate(_PLAIN)
                         for w in node[1]]
                if os.path.basename(words[0]) not in METADATA_CMDS or any(
                        re.search(r"-(exec|execdir|ok|okdir|fprint\w*|fls|x|X)$|--exec", w)
                        for w in words[1:]):
                    return False
        return True
    try:
        budget = _Budget()
        budget.start = budget.start if start is None else start
        tree = _Parser(command, budget).script() if tree is None else tree
        return bool(tree) and plain(tree)
    except (_Limit, RecursionError):
        return False


# ── shell evaluator ─────────────────────────────────────────────────────────────────────────────
_SPLIT = "\ue00c"   # word splitting of an unquoted expansion
_END = "\ue00d"     # end of a _MARK root
_MARKED = re.compile(f"{_MARK}([^{_END}]*){_END}")
_GLOB_CHARS = re.compile(f"[{_STAR}{_QM}{_LB}{_RB}{_UNK}]")
_FIELD_SEP = re.compile(f"[{_SPLIT}{_ARR}]+")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)(?:\ue002[^=]*\ue003)?(\+?)=")
_WS = re.compile(r"\s+")

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "rbash", "csh", "tcsh"}
SEARCHERS = {"rg", "ag", "ack", "ugrep", "ug", "rga", "pt", "sift"}
GREPS = {"grep", "egrep", "fgrep", "ggrep", "zgrep", "bzgrep", "xzgrep", "zstdgrep", "rgrep",
         "zegrep", "zfgrep", "pcregrep", "pcre2grep"}
_COPIERS = {"tar", "bsdtar", "gtar", "rsync", "cp", "zip", "dd", "rclone", "restic", "borg", "7z", "ditto"}
_SCANNERS = SEARCHERS | GREPS | {"tar", "rsync", "xargs", "find", "fd"}
_INTERPRETER = re.compile(r"(?:python|pypy|perl|ruby|node|nodejs|php|lua|osascript|deno|bun|Rscript"
                          r"|swift|tclsh|ipython)[\d.]*$")
# wrapper -> (options that take a value, positional arguments before the command)
_WRAPPERS = {
    "sudo": ("-u -g -h -p -C -D -R -T -U -r -t --user --group --chdir", 0), "doas": ("-u -C", 0),
    "nice": ("-n --adjustment", 0), "ionice": ("-c -n -p", 0), "nohup": ("", 0),
    "time": ("-f -o", 0), "gtime": ("-f -o", 0), "timeout": ("-s -k --signal --kill-after", 1),
    "gtimeout": ("-s -k", 1), "stdbuf": ("-i -o -e", 0), "setsid": ("", 0), "command": ("", 0),
    "builtin": ("", 0), "exec": ("-a", 0), "noglob": ("", 0), "nocorrect": ("", 0), "-": ("", 0),
    "caffeinate": ("-t -w", 0), "busybox": ("", 0), "toybox": ("", 0),
    "npx": ("-p --package", 0), "bunx": ("", 0), "uvx": ("--from --with", 0),
    "flock": ("-w -E --timeout", 1), "chroot": ("", 1), "unbuffer": ("", 0),
    "strace": ("-o -e -p -s", 0), "ltrace": ("-o -e", 0), "arch": ("-arch", 0), "xcrun": ("", 0),
    "gosu": ("", 1), "su-exec": ("", 1), "taskset": ("", 1), "chronic": ("", 0),
    "systemd-run": ("-u -p", 0), "coproc": ("", 0), "then": ("", 0), "do": ("", 0),
    "script": ("-t", 1), "entr": ("", 0), "rtk": ("", 0), "eatmydata": ("", 0),
}
_RUNNERS = {"uv", "poetry", "pipx", "pipenv", "conda", "mise", "op", "hatch", "pdm", "direnv",
            "bundle", "npm", "pnpm", "yarn", "doppler"}
_FILTERS = {"tee", "head", "tail", "sort", "uniq", "sed", "gsed", "awk", "gawk", "mawk", "nawk",
            "tr", "cut", "rev", "tac", "nl", "column", "paste", "fold", "fmt", "expand", "sponge",
            "pv", "strings", "less", "more", "cat", "bat", "batcat", "shuf", "comm", "join", "iconv",
            "jq", "yq"} | GREPS | SEARCHERS
_DATA = {"git", "gh", "glab", "hub", "psql", "mysql", "sqlite3", "duckdb", "jq", "yq", "curl",
         "wget", "mail", "pbcopy", "wl-copy", "xclip", "claude", "codex", "hermes", "redis-cli",
         "mongosh", "patch", "sha256sum", "shasum", "md5", "md5sum", "base64", "openssl", "wc",
         "nc", "docker", "podman", "kubectl", "nerdctl", "ssh", "scp"} | _FILTERS
_LS = ("ls", "gls", "eza", "exa", "lsd")
_NO_PATHS = {"chmod", "chown", "chgrp", "chflags", "xattr", "diskutil", "stow", "mdls",
             "tr", "expr", "let", "seq", "sleep", "kill", "wait", "date", "exit", "return",
             "break", "continue", "ulimit", "umask", "jobs", "fg", "bg", "bind", "complete",
             "test", "[", "which", "whence", "type", "hash", "getopts", "tput", "stty", "uname",
             "whoami", "id", "hostname"}
_DECLARE = {"export", "local", "declare", "typeset", "readonly", "integer"}
# options whose value is text, never a path
_TEXT_OPTS = {
    "cut": "-d -f -c -b", "sort": "-t -k", "column": "-s -c", "paste": "-d", "head": "-n -c",
    "tail": "-n -c", "curl": "-H -d -X -u -A -e -w --data --data-raw --header --request",
    "git": "-C -m --message -c --author --date --format --grep -S -G",
    "gh": "-m -b -t -R -q --message --body --title --repo --jq --label --json --search --notes",
    "awk": "-F -v", "gawk": "-F -v", "mawk": "-F -v", "nawk": "-F -v", "jq": "--indent",
    "split": "-l -b -a", "nl": "-s -b -w", "date": "-d -f -r -j", "tar": "--exclude --transform",
    "rsync": "--exclude --include -e --rsh",
    "scp": "-i -P -o -F -J -l -c -S", "ssh": "", "join": "-t", "zip": "-x -i",
    "patch": "-p",
}
_SEARCH_LETTERS = {"grep": "efABCmDd", "rg": "efABCmgtTrjMEd", "ag": "ABCGmpW", "ack": "ABCm"}
_SEARCH_LONG = {"--regexp", "--file", "--after-context", "--before-context", "--context",
                "--max-count", "--include", "--exclude", "--exclude-dir", "--exclude-from",
                "--glob", "--iglob", "--type", "--type-not", "--type-add", "--replace", "--threads",
                "--max-columns", "--encoding", "--max-depth", "--max-filesize", "--sort", "--sortr",
                "--colors", "--engine", "--ignore-file", "--label", "--directories",
                "--devices", "--binary-files", "--depth", "--ignore", "--ignore-dir",
                "--context-separator", "--field-match-separator", "--pre", "--pre-glob"}
_LIST_OPTS = {"-T", "-a", "--files-from", "--arg-file", "--files0-from", "-files0-from", "-@"}
_STORE_EXT = {"md", "json", "jsonl", "txt", "db", "log", "sqlite", "sqlite3", "yaml", "yml", "bak",
              "gz", "zst", "lock", "toml"}

_FIND_VALUES = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex",
                "-type", "-maxdepth", "-mindepth", "-newer", "-size", "-mtime", "-mmin", "-atime",
                "-ctime", "-cmin", "-amin", "-user", "-group", "-perm"}
# Exact names that share an extension with store files but are never one of them.
_KNOWN_FILES = {"agents.md", "claude.md", "readme.md", "skill.md", "changelog.md", "package.json",
                "tsconfig.json", "settings.json", "loop-governance.db"}
_KNOWN_NAMES = {"node_modules", "makefile", "dockerfile", "license", "readme", "__pycache__", "venv",
                "dist", "build", "target", "src", "bin", "gemfile", "rakefile", "justfile", "procfile"}
_LISTERS = re.compile(r"\bi?glob\b|\b(?:listdir|scandir|iterdir|readdir(?:Sync)?|opendir)\b|\bDir\s*[\[.]")
_READERS = re.compile(r"\bopen\s*\(|read_text|read_bytes|readFile|File\.read|\bIO\.|<\$?\w+>|file_get_contents")
_WALKERS = re.compile(
    r"\bwalk(?:Sync)?\s*\(|\bfwalk\s*\(|\brglob\b|\*\*|recursive\s*[:=]\s*(?:true|1)|\bcopytree\b"
    r"|\bmake_archive\b|\bFile::Find\b|\bFind\.find\b|\bfind\s*\(\s*(?:sub|\\&)|\bRecursiveDirectoryIterator\b"
    r"|\bcp_r\b|\bcp(?:Sync)?\s*\(|\btarfile\b"
    r"|['\"](?:/[\w./-]{0,80}/)?(?:rg|ag|ack|[efz]?grep|tar|rsync|cp|zip|find)['\"]", re.I)
_CALLED = re.compile(r"(?:system|popen\w*|\brun|\bcall|check_\w+|getoutput|getstatusoutput|\bexec(?:Sync)?"
                     r"|\bspawn\w*|do shell script|qx|%x)\s*\(?\s*[rbfRBF]{0,2}$")
_PROCESS = re.compile(r"system|popen|subprocess|exec(?!_module|utable)|spawn|check_output|\brun\s*\(|do shell script"  # adversarial-ignore: dangerous-eval
                      r"|qx|`|\$\(|%x", re.I)
_HOME_EXPR = re.compile(
    r"(?:pathlib\.)?Path\.home\(\)|(?:os\.path\.)?expanduser\(\s*['\"]~/?['\"]\s*\)"
    r"|Path\(\s*['\"]~/?['\"]\s*\)\.expanduser\(\)|(?:os\.)?environ(?:\.get)?[\[(]\s*['\"]HOME['\"][^\])]{0,200}[\])]"
    r"|(?:os\.)?getenv\(\s*['\"]HOME['\"][^)]{0,200}\)|(?:os\.)?homedir\(\)|process\.env\.HOME\b"
    r"|\$?ENV[\[{]\s*['\"]?HOME['\"]?\s*[\]}]|Dir\.home\b")
_JOINED = re.compile(r"\s*\)*\s*(?:/|,|\+|\.joinpath\()\s*f?(['\"])([^'\"\n]{1,300})\1")
_QUOTE = re.compile(r"\'\'\'|\"\"\"|['\"`]")
_QUOTED = {"'": re.compile(r"(?:[^'\\\n]|\\.)*", re.S), '"': re.compile(r'(?:[^"\\\n]|\\.)*', re.S),
           "`": re.compile(r"(?:[^`\\]|\\.)*", re.S),
           "'''": re.compile(r"(?:[^'\\]|\\.|'(?!''))*", re.S),
           '"""': re.compile(r'(?:[^"\\]|\\.|"(?!""))*', re.S)}
_TEXT_BEFORE = re.compile(
    r"(?:split|strip|(?<!path\.)(?<!Path\.)(?<!File\.)join|replace(?:\([^()]{1,40},)?|startswith|endswith"
    r"|partition|count|index|(?<!Find\.)find|sep\s*=|end\s*="
    r"|startsWith|endsWith|includes|==|!=|\bin|\+|[^/]/)\s*\(?\s*$")
_TEXT_AFTER = re.compile(r"\s*(?:\.join|\.replace|in\b|\+|==|!=)")


def _literals(text: str, budget: _Budget) -> Iterable:
    """(start, end, content) of each string literal of a program. A quote that is never closed is
    charged for the text searched, so many of them hit the limit instead of taking forever."""
    i = 0
    while m := _QUOTE.search(text, i):
        for q in dict.fromkeys((m.group(0), m.group(0)[0])):
            body = _QUOTED[q].match(text, m.start() + len(q))
            if text.startswith(q, body.end()):
                i = body.end() + len(q)
                yield m.start(), i, body.group(0)
                break
            budget.spend(1 + (body.end() - m.start()) // 16)
        else:
            i = m.start() + 1


def _plain(s: str) -> str:
    return s.translate(_PLAIN)


def _mark(root: str) -> str:
    return f"{_MARK}{_WS.sub(_SP, root)}{_END}"


def _class_has(body: str, ch: str) -> bool:
    neg = body[:1] in ("!", "^")
    body = body[1:] if neg else body
    if "[:" in _plain(body):
        return True
    hit, i = False, 0
    while i < len(body):
        if body[i + 1:i + 2] == "-" and i + 2 < len(body):
            hit = hit or body[i] <= ch <= body[i + 2]
            i += 3
        else:
            hit = hit or body[i] == ch
            i += 1
    return hit != neg


def _glob_tokens(pat: str) -> list:
    out, i = [], 0
    while i < len(pat):
        c = pat[i]
        if c in (_STAR, _UNK):
            if not out or out[-1] is not None:
                out.append(None)
        elif c == _QM:
            out.append(("", ""))
        elif c == _LB:
            j = pat.find(_RB, i + 2)
            if j < 0:
                out.append("[")
            else:
                out.append(("[", pat[i + 1:j]))
                i = j
        else:
            out.append(_plain(c))
        i += 1
    return out


def _glob_match(tokens: list, name: str, dots: bool) -> bool:
    """Match one path component; linear backtracking, so no pattern is slow."""
    if name.startswith(".") and not dots and tokens and not isinstance(tokens[0], str):
        return False
    i = j = 0
    star, mark = -1, 0
    while j < len(name):
        t = tokens[i] if i < len(tokens) else False
        if t is None:
            star, mark = i, j
            i += 1
        elif t is not False and (t == name[j] if isinstance(t, str) else
                                 not t[0] or _class_has(t[1], name[j])):
            i, j = i + 1, j + 1
        elif star >= 0:
            mark += 1
            i, j = star + 1, mark
        else:
            return False
    return all(t is None for t in tokens[i:])


def _braces(s: str, budget: _Budget) -> list:
    """Brace expansion of the active braces in s."""
    if _LC not in s:
        return [s]
    match, commas, stack = {}, {}, []
    for k, c in enumerate(s):
        if c == _LC:
            stack.append((k, []))
        elif c == _CM and stack:
            stack[-1][1].append(k)
        elif c == _RC and stack:
            start, cuts = stack.pop()
            match[start], commas[start] = k, cuts

    def go(i: int, j: int) -> list:
        budget.enter()
        out, buf, k = [""], i, i
        while k < j:
            if s[k] == _LC and k in match:
                end, cuts = match[k], commas[k]
                if cuts:
                    edges = [k, *cuts, end]
                    alts = [x for a, b in zip(edges, edges[1:]) for x in go(a + 1, b)]
                else:
                    r = re.match(r"(-?\d+|\w)\.\.(-?\d+|\w)(?:\.\.-?\d+)?$", s[k + 1:end])
                    alts = _span(r.group(1), r.group(2), budget) if r else \
                        [_LC + x + _RC for x in go(k + 1, end)]
                lead = s[buf:k]
                budget.spend(len(out) * len(alts) + sum(map(len, alts)) // 16)
                out = [o + lead + a for o in out for a in alts]
                k = buf = end + 1
            else:
                k += 1
        budget.leave()
        tail = s[buf:j]
        return [o + tail for o in out]
    return go(0, len(s))


def _span(a: str, b: str, budget: _Budget) -> list:
    try:
        x, y = int(a), int(b)
        width = max(len(a), len(b)) if a.startswith("0") or b.startswith("0") else 0
        budget.spend(abs(y - x) + 1)
        return [str(n).zfill(width) for n in range(min(x, y), max(x, y) + 1)]
    except ValueError:
        x, y = sorted((ord(a[0]), ord(b[0])))
        budget.spend(y - x + 1)
        return [chr(n) for n in range(x, y + 1)]


def _join(a: tuple, b: tuple) -> tuple:
    return a if a is b or a == b else tuple(dict.fromkeys(a + b))


class _Env:
    """What the shell may know at one point: every variable and the working directory hold ALL the
    values they may have, because a command that sets them may not have run or may have failed."""
    __slots__ = ("vars", "owned", "cwds", "old", "pos", "broken", "sure", "dead")

    def __init__(self, cwds: tuple) -> None:
        self.vars, self.owned = {}, True
        self.cwds, self.old, self.pos = cwds, (), ()
        self.broken: Optional[_Env] = None   # state on the path where an && chain stopped
        self.sure, self.dead = True, ""

    def fork(self) -> "_Env":
        e = _Env(self.cwds)
        e.vars, e.old, e.pos = self.vars, self.old, self.pos
        e.owned = self.owned = False
        return e

    def set(self, name: str, values: tuple) -> None:
        if not self.owned:
            self.vars, self.owned = dict(self.vars), True
        self.vars[name] = values


class _Shell:
    """Runs a parsed script without running it: finds the paths each command would read.
    self.paths collects (real path, recursive); a scan judged with the caller's stores later."""

    def __init__(self, cwd: str, budget: _Budget) -> None:
        self.b = budget
        self.paths: dict = {}
        self.files: dict = {}      # text written to a file by this command
        self.funcs: dict = {}
        self.called: set = set()
        self.aliases: dict = {}
        self.active: list = []
        self.listed: dict = {}
        self.walked = 0
        self.loops = 0
        self.leaves: dict = {"loop": [], "return": []}   # states at a break or return, per construct
        self.soft = False          # text that may not be commands: judge only known searchers
        self.dots = False
        self.stdin: Optional[str] = None
        self.env = _Env((os.path.normpath(os.path.join(os.getcwd(), cwd)),))
        self.roots = []
        for root, _, _ in STORES.values():
            real = _real(str(root))
            for r in dict.fromkeys((os.path.normpath(str(root)), real)):
                self.roots.append((_fold(r).strip("/").split("/"), real))

    # state
    def absorb(self, env: _Env, other: _Env) -> None:
        env.cwds, env.old = _join(env.cwds, other.cwds), _join(env.old, other.old)
        if env.pos is not other.pos and env.pos != other.pos:
            n = max(len(env.pos), len(other.pos))
            pad = lambda p: p + ((),) * (n - len(p))  # noqa: E731
            env.pos = tuple(_join(a, b) for a, b in zip(pad(env.pos), pad(other.pos)))
        if env.vars is other.vars:
            return
        self.b.spend(len(env.vars) + len(other.vars))
        for k in list(dict.fromkeys([*env.vars, *other.vars])):
            a, b = self.var(k, env), self.var(k, other)
            if a is not b and a != b:
                env.set(k, _join(a, b))

    def settle(self, env: _Env) -> None:
        if env.broken:
            self.absorb(env, env.broken)
            env.broken = None
        env.sure = True

    def may_fail(self, env: _Env, before: _Env) -> None:
        if env.broken:
            self.absorb(env.broken, before)
        else:
            env.broken = before

    def var(self, name: str, env: _Env) -> tuple:
        if name in env.vars:
            return env.vars[name]
        if name == "HOME":
            return (str(HOME),)
        if name == "PWD":
            return env.cwds or (_UNK,)
        if name == "OLDPWD":
            return env.old or (_UNK,)
        if name in ("@", "*"):
            return (_ARR.join(v for p in env.pos for v in p),)
        if name.isdigit() and name != "0":
            n = int(name) - 1
            return env.pos[n] if n < len(env.pos) else ("",)
        if name in ("USER", "LOGNAME"):
            return (_user(),)
        val = os.environ.get(name, "")
        return (val.translate(_STRIP),) if val.startswith("/") else (_UNK,)

    # expansion
    def texts(self, word: list, env: _Env, assign: bool = False) -> tuple:
        """All values a word may have, before splitting, and whether part of it was quoted."""
        acc, buf, quoted = [""], [], False
        for part in word:
            kind = part[0]
            if kind == "lit":
                quoted = quoted or part[2]
                vals = (part[1],)
            elif kind == "raw":
                quoted, vals = True, (part[1],)
            elif kind == "var":
                quoted = quoted or part[4]
                vals = self.param(part, env)
                if "IFS" in env.vars and not (part[4] or assign):
                    vals = tuple(self.separated(v, env) for v in vals)
                vals = tuple(self.unquoted(v, part[4] or assign) for v in vals)
            elif kind == "cmd":
                quoted = quoted or part[2]
                vals = (self.unquoted(self.sub(part[1], env).rstrip("\n"), part[2] or assign),)
            elif kind == "psub":
                name = f"/dev/fd/g{len(self.files)}"
                self.files[name] = self.sub(part[1], env)
                vals = (name,)
            elif kind == "arith":
                self.texts(part[1], env)
                vals = (_UNK,)
            else:
                vals = (_ARR.join(f for w in part[1] for f in self.flat(w, env)),)
            if len(vals) == 1:
                buf.append(vals[0])
            else:
                lead = "".join(buf)
                self.b.spend(len(acc) * len(vals) * (1 + len(lead) // 64))
                acc, buf = [a + lead + v for a in acc for v in vals], []
        tail = "".join(buf)
        self.b.spend(1 + len(word) + len(acc) * (1 + len(tail) // 64))
        return [a + tail for a in acc], quoted

    def separated(self, v: str, env: _Env) -> str:
        """v with the characters of a changed IFS as blanks."""
        marks = "".join(env.vars.get("IFS", ()))
        self.b.spend(1 + len(v) // 64)
        return v.translate({ord(c): " " for c in marks if c in ":,;|/"}) if len(marks) < 64 else v

    @staticmethod
    def unquoted(v: str, quoted: bool) -> str:
        return v if quoted else _WS.sub(_SPLIT, v).translate(_GLOB_ACTIVE)

    def param(self, part: tuple, env: _Env) -> tuple:
        _, name, op, rest, _, flags, index = part
        vals = self.var(name, env)
        if "!" in flags:
            vals = tuple(dict.fromkeys(x for v in vals for x in (
                self.var(v, env) if re.fullmatch(r"\w+", v) else (_UNK,))))
        if "#" in flags and name not in "#":
            return (_UNK,)
        if not op and not rest:
            return vals
        if op == ":" and (name in ("@", "*") or any(_ARR in v for v in vals)) and \
                not re.match(r"\s*[-=+?]", "".join(p[1] for p in rest[:1] if p[0] == "lit")):
            return vals                    # a slice of a list: any of its elements
        words = tuple(self.texts(rest, env)[0]) if rest else ("",)
        words = tuple(t for w in words for t in self.tilde(w, env))
        kind = op.lstrip(":")[:1]
        if kind in ("-", "=") and op != ":":
            known = tuple(v for v in vals if v and v != _UNK)
            out = known if known and len(known) == len(vals) else _join(vals, words)
            if kind == "=":
                env.set(name, out)
            return out
        if kind == "+":
            return _join(words, ("",))
        if kind == "?":
            return vals
        out: list = []
        for v in vals:
            for w in words:
                self.b.spend(1 + len(v) // 64)
                out += self.trim(v, op, _plain(w))
        return tuple(dict.fromkeys(out))

    @staticmethod
    def trim(v: str, op: str, w: str) -> list:
        if not op:                         # malformed: the shell itself would reject it
            return [v]
        if op[0] == "%":
            if re.fullmatch(r"(?:/\*){2,}", w):
                return [v.rsplit("/", n)[0] for n in range(1, w.count("/") + 1)]
            if w == "/*":
                return [v.rsplit("/", 1)[0] if op == "%" else v.split("/", 1)[0]]
            if not re.search(r"[*?\[]", w):
                return [v[:-len(w)] if w and v.endswith(w) else v]
            return [v, v.rsplit("/", 1)[0]]
        if op[0] == "#":
            if w == "*/":
                return [v.rsplit("/", 1)[-1] if op == "##" else v.split("/", 1)[-1]]
            if not re.search(r"[*?\[]", w):
                return [v[len(w):] if w and v.startswith(w) else v]
            return [v, v.rsplit("/", 1)[-1]]
        if op[0] == "/":
            old, _, new = w.partition("/")
            return [v.replace(old, new, -1 if op == "//" else 1) if old else v]
        if op == ":":
            m = re.fullmatch(r"\s*(\d+)(?::(\d+))?", w)
            if m:
                a = int(m.group(1))
                return [v[a:a + int(m.group(2))] if m.group(2) else v[a:]]
        if op[0] in "^,":
            return [v.upper() if op[0] == "^" else v.lower(), v]
        return [v]

    def homes(self, env: _Env) -> tuple:
        return _join((str(HOME),), env.vars.get("HOME", ()))

    def tilde(self, s: str, env: _Env) -> list:
        if _TL not in s:
            return [s]
        out = [s]
        if s[0] == _TL:
            user, slash, rest = s[1:].partition("/")
            dirs = {"": self.homes(env), "+": env.cwds, "-": env.old}.get(user)
            if dirs is None and user in (_user(), os.environ.get("USER"), HOME.name):
                dirs = self.homes(env)
            out = [d + slash + rest for d in dirs] if dirs is not None else out
        fixed = []
        for t in out:
            if _TL in t:
                t = re.sub(rf"(?<=[=:]){_TL}(?=[/:]|$)", lambda m: str(HOME), t)
            fixed.append(t.replace(_TL, "~"))
        return fixed

    def fields(self, word: list, env: _Env) -> list:
        """Alternatives of the word, each a list of fields. Glob characters stay active."""
        texts, quoted = self.texts(word, env)
        out = []
        for t in texts:
            if not t:
                out.append([""] if quoted else [])
                continue
            pieces = [p for p in _FIELD_SEP.split(t) if p] if _SPLIT in t or _ARR in t else [t]
            out.append([x for p in pieces for b in _braces(p, self.b) for x in self.tilde(b, env)])
        return out

    def flat(self, word: list, env: _Env) -> list:
        return [f for alt in self.fields(word, env) for f in alt]

    def value(self, word: list, env: _Env) -> tuple:
        """The values an assignment gives: no splitting or globbing, tilde after = and :."""
        out = []
        for t in self.texts(word, env, assign=True)[0]:
            out += [_plain(x) if _MARK not in x else x for x in self.tilde(t, env)]
        return tuple(dict.fromkeys(out))

    def sub(self, items: list, env: _Env) -> str:
        held = self.stdin
        out = self.script(items, env.fork(), held)
        self.stdin = held
        return out

    # paths
    def add(self, path: str, recursive: bool) -> None:
        self.paths[(_fold(path), recursive)] = None
        if len(self.paths) > MAX_PATHS:
            raise _Limit(f"more than {MAX_PATHS} paths")

    def near(self, path: str) -> bool:
        """Whether path is a directory above a store or lies inside one."""
        p = _fold(path)
        return any(_under(_fold(real), p) or _under(p, _fold(real)) for _, real in self.roots)

    def resolve(self, text: str, env: _Env) -> list:
        """The real paths a word may name, with True where a ** makes the reading recursive."""
        if not text or text[0] == _UNK or len(text) > 4096 and len(os.path.normpath(text)) > 4096:
            return []
        out: list = []
        for p in ([text] if text[0] == "/" else [f"{c}/{text}" for c in env.cwds]):
            self.b.spend(2 + len(p) // 64)
            if _GLOB_CHARS.search(p):
                self.globbed(p, out)
            else:
                out.append((_real(_plain(p)) if len(p) < 4096 else _plain(p), False))
        return out

    def globbed(self, p: str, out: list) -> None:
        comps: list = []
        for c in p.split("/"):
            if c == "..":
                comps = comps[:-1]
            elif c and c != ".":
                comps.append(c)
        self.b.enter()
        toks = [_glob_tokens(_fold(c)) if _GLOB_CHARS.search(c) else None for c in comps]
        for names, real in self.roots:
            for k, c in enumerate(comps):
                if c == _STAR * 2:
                    if k + 1 < len(comps) and self.foreign(_plain(comps[-1])):
                        break
                    out.append(("/" + "/".join(names[:k]), True))
                    break
                if k == len(names):
                    rest = [_plain(x).replace(_UNK, "*") for x in comps[k + 1:]]
                    entries = [_plain(c)] if toks[k] is None else [
                        e for e, _ in self.listing(real) if self.match(toks[k], e)]
                    found = ["/".join([real, e, *rest]) for e in entries]
                    if any(toks[:k + 1]) and not any(toks[k + 1:]) and _UNK not in p:
                        found = [f for f in found if os.path.lexists(f)]
                    out += [(f, False) for f in found]
                    break
                if not (_fold(_plain(c)) == names[k] if toks[k] is None
                        else self.match(toks[k], names[k])):
                    break
            else:
                out.append(("/" + "/".join(names[:len(comps)]), False))
        if _UNK not in p:
            self.links("/", comps, 0, out)
        self.b.leave()

    def match(self, tokens: list, name: str) -> bool:
        self.b.spend(1 + len(tokens) // 8)
        return _glob_match(tokens, _fold(name), self.dots)

    def listing(self, folder: str) -> list:
        """(name, is a symlink or a directory) of a folder; the whole command shares MAX_WALK."""
        if folder not in self.listed:
            got = []
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        self.walked += 1
                        if self.walked > MAX_WALK:
                            raise _Limit(f"a pattern reads more than {MAX_WALK} directory entries")
                        got.append((e.name, "l" if e.is_symlink() else
                                    "d" if e.is_dir(follow_symlinks=False) else ""))
            except OSError:
                pass  # the shell runs as the same user, so it cannot expand a pattern here either
            self.listed[folder] = got
        return self.listed[folder]

    def links(self, folder: str, comps: list, k: int, out: list) -> None:
        """Follow a pattern on disk only to find symlinks: a store behind one is not in the text."""
        while k < len(comps) and not _GLOB_CHARS.search(comps[k]):
            folder = os.path.join(folder, _plain(comps[k]))
            k += 1
        real = _real(folder)
        rest = comps[k:]
        if not rest:                       # a pattern only ever names what is there
            if os.path.lexists(folder):
                out.append((real, False))
            return
        if _fold(real) != _fold(folder) and self.near(real):
            self.globbed("/".join([real, *rest]), out)
            return
        if any(_under(_fold(real), _fold(r)) for _, r in self.roots):
            return
        tokens = _glob_tokens(_fold(rest[0]))
        for name, kind in self.listing(real):
            if kind and (kind == "l" or len(rest) > 1) and self.match(tokens, name):
                self.b.spend(4)
                self.links(os.path.join(real, name), comps, k + 1, out)

    def operand(self, text: str, env: _Env, recursive: bool) -> None:
        """One argument that may name something to read."""
        if self.marked(text) or re.match(r"(?!file:)[a-zA-Z][\w+.-]*://", text[:64]):
            return
        pieces = [text]
        if text[:1] != "/" and re.search(r"[=:,]", text[:4096]) and (
                len(text) <= 1024 or len(text) <= 4096 and not _WS.search(text)):
            pieces += re.split(r"[=:,]", text)
        for piece in pieces:
            for path, forced in self.resolve(piece, env):
                self.add(path, recursive or forced)

    def marked(self, text: Optional[str]) -> bool:
        """Judge every 'names found under root' in text as a scan of that root."""
        if not text or _MARK not in text:
            return False
        for root in _MARKED.findall(text):
            self.add(root.replace(_SP, " "), True)
        return True

    def scan_cwd(self, env: _Env) -> None:
        for c in env.cwds:
            self.add(_real(c), True)

    def found(self, roots: list, env: _Env, narrowed: bool) -> str:
        """Output of a command that lists names under roots."""
        if narrowed:
            return _UNK + "\n"
        out = []
        for r in roots:
            if _MARK in r:
                out.append(r)
                continue
            for path, _ in self.resolve(r, env):
                out.append(_mark(path) if self.near(path) else f"{path}/{_UNK}")
        return "\n".join(out or [_UNK]) + "\n"

    def file_key(self, text: str, env: _Env) -> str:
        return os.path.normpath(os.path.join(env.cwds[0] if env.cwds else "/", _plain(text)))

    def read_file(self, text: str, env: _Env) -> str:
        return self.files.get(self.file_key(text, env), _UNK)

    def write_file(self, text: str, env: _Env, data: str) -> None:
        key = self.file_key(text, env)
        old = self.files.get(key, "")
        self.b.spend(1 + (len(old) + len(data)) // 64)
        if data not in old:
            self.files[key] = old + data

    # structure
    def script(self, items: list, env: _Env, stdin: Optional[str]) -> str:
        self.b.enter()
        out = []
        for op, nodes in items:
            self.b.spend()
            if op == "||":
                other = env.fork()
                if env.broken:
                    self.absorb(other, env.broken)
                out.append(self.pipeline(nodes, other, stdin))
                self.settle(other)
                env.broken, env.sure = None, False
                if not other.dead:
                    self.absorb(env, other)
                continue
            if op == "&&":
                if not env.sure:
                    self.may_fail(env, env.fork())
            else:
                self.settle(env)
            out.append(self.pipeline(nodes, env, stdin))
        self.settle(env)
        self.b.leave()
        return "".join(out)

    def pipeline(self, nodes: list, env: _Env, stdin: Optional[str]) -> str:
        if len(nodes) == 1:
            return self.node(nodes[0], env, stdin)
        for node in nodes:
            stage = env.fork()
            stdin = self.node(node, stage, stdin)
        stage.broken = None
        self.absorb(env, stage)       # zsh runs the last stage in the current shell
        env.sure = False
        return stdin or ""

    def node(self, node: tuple, env: _Env, stdin: Optional[str]) -> str:
        kind = node[0]
        self.stdin = stdin
        if kind == "simple":
            return self.simple(node, env, stdin)
        if kind == "func":
            for w in node[1]:
                for name in self.flat(w, env):
                    bodies = self.funcs.setdefault(_plain(name), [])
                    if not any(b is node[2] for b in bodies):
                        bodies.append(node[2])
            return ""
        stdin, sinks = self.redirect(node[-1], env, stdin)
        out = ""
        if kind == "words":
            for w in node[1]:
                self.texts(w, env)
            env.sure = False
        elif kind == "sub":
            out = self.script(node[1], env.fork(), stdin)
            env.sure = False
        elif kind == "group":
            out = self.script(node[1], env, stdin)
            env.sure = False
        elif kind == "if":
            out = self.branches(node[1], node[2], env, stdin)
        elif kind == "case":
            for w in node[1]:
                self.texts(w, env)
            out = self.merge([(b, env.fork()) for b in node[2]], env, stdin, keep=True)
        elif kind == "while":
            out = self.loop(node[1] + node[2], env, stdin)
        elif kind == "for":
            _, names, words, body, _ = node
            values = tuple(dict.fromkeys(f for w in words for f in self.flat(w, env))) \
                if words is not None else self.var("@", env)
            for w in names:
                for name in self.flat(w, env):
                    env.set(_plain(name), values or ("",))
            out = self.loop(body, env, stdin)
        return self.emit(out, sinks, env)

    def branches(self, parts: list, has_else: bool, env: _Env, stdin: Optional[str]) -> str:
        """if: parts are condition, body, condition, body, ..., and the else body last."""
        outs, ends, k = [], [], 0
        while k < len(parts):
            if k + 1 < len(parts):
                outs.append(self.script(parts[k], env, stdin))
                k += 1
            ends.append((parts[k], env.fork()))
            k += 1
        return "".join(outs) + self.merge(ends, env, stdin, keep=not has_else)

    def merge(self, bodies: list, env: _Env, stdin: Optional[str], keep: bool) -> str:
        """Run alternatives; the state after them may be that of any that did not leave."""
        outs, alive = [], []
        for body, e in bodies:
            outs.append(self.script(body, e, stdin))
            if not e.dead:
                alive.append(e)
        if alive and not keep:
            first = alive.pop(0)
            env.vars, env.cwds, env.old, env.pos = first.vars, first.cwds, first.old, first.pos
            env.owned = first.owned = False
        elif not alive and not keep and bodies:
            env.dead = bodies[0][1].dead
        for e in alive:
            self.absorb(env, e)
        env.sure = False
        return "".join(outs)

    def loop(self, body: list, env: _Env, stdin: Optional[str]) -> str:
        out = ""
        self.loops += 1
        left: list = []
        for _ in range(4):
            before = (env.vars, env.cwds, env.pos)
            e = env.fork()
            self.leaves["loop"].append([])
            out += self.script(body, e, stdin)
            left = self.leaves["loop"].pop()
            self.absorb(env, e)
            for how, e in left:
                if how == "continue":      # the next round starts in this state
                    self.absorb(env, e)
            if env.cwds == before[1] and env.pos == before[2] and (
                    env.vars is before[0] or env.vars == before[0]):
                break
        self.loops -= 1
        for _, e in left:
            self.absorb(env, e)
        env.sure = False
        return out

    def redirect(self, redirs: list, env: _Env, stdin: Optional[str]) -> tuple:
        sinks = []
        for r in redirs:
            op, main = r["op"], r["fd"] in ("", "0")
            if op == "<<":
                text = self.texts(r["parts"], env)[0][0] if r["parts"] else r["text"]
                if r["script"]:
                    self.script(r["script"], env.fork(), None)
                stdin = text if main else stdin
                continue
            if op == "<<<":
                stdin = "\n".join(self.value(r["word"], env)) + "\n"
                continue
            for t in self.flat(r["word"], env):
                if op in (">&", "<&") and re.fullmatch(r"\d*-?", _plain(t)):
                    continue
                if t.startswith("/dev/fd/g"):
                    stdin = self.files[t] if op[0] == "<" and main else stdin
                    continue
                if not self.marked(t):
                    for path, _ in self.resolve(t, env):
                        self.add(path, False)
                if op[0] == "<":
                    if main:               # rg searches the folder when stdin is no pipe or file
                        stdin = None if _plain(t) == "/dev/null" else self.read_file(t, env)
                elif r["fd"] in ("", "1"):
                    sinks.append(t)
        return stdin, sinks

    def emit(self, out: str, sinks: list, env: _Env) -> str:
        for t in sinks:
            self.write_file(t, env, out)
        return "" if sinks else out

    def simple(self, node: tuple, env: _Env, stdin: Optional[str]) -> str:
        words, k = node[1], 0
        sets = []
        while k < len(words):
            m = words[k] and words[k][0][0] == "lit" and not words[k][0][2] and \
                _ASSIGN.match(words[k][0][1])
            if not m:
                break
            sets.append((m, words[k]))
            k += 1
        stdin, sinks = self.redirect(node[2], env, stdin)
        self.stdin = stdin
        if k == len(words):
            for m, w in sets:
                self.assign(m, w, env)
            return self.emit(stdin or "" if not words else "", sinks, env)   # $(<file)
        target = env
        if sets:
            target = env.fork()
            for m, w in sets:
                self.assign(m, w, target)
        alts = [self.fields(w, target) for w in words[k:]]
        heads = alts[0]
        name = _plain(heads[0][0]) if heads and heads[0] else ""
        if name in _DECLARE:
            for w in words[k + 1:]:
                m = w and w[0][0] == "lit" and _ASSIGN.match(w[0][1])
                if m:
                    self.assign(m, w, target)
                else:
                    for f in self.flat(w, target):
                        m = re.match(r"(\w+)=(.*)", f, re.S)
                        if m:
                            target.set(m.group(1), (_plain(m.group(2)),))
            return self.emit("", sinks, env)
        args = alts[-1][-1] if len(alts) > 1 and alts[-1] else []
        out = self.each(self.commands(alts), target, stdin)
        if target is not env:
            env.cwds, env.old = _join(env.cwds, target.cwds), _join(env.old, target.old)
        env.set("_", (args[-1] if args else name,))
        return self.emit(out, sinks, env)

    def commands(self, alts: list) -> list:
        """The commands a line may be when its words have several possible values: every combination
        of a few values, else each value once beside the others' and all of them in one command."""
        total = 1
        for alt in alts:
            total *= max(1, len(alt))
        if total == 1:
            return [[f for alt in alts for fields in alt for f in fields]]
        if total <= 32:
            out = [()]
            for alt in alts:
                out = [c + tuple(fields) for c in out for fields in alt or [()]]
            self.b.spend(len(alts) * total)
        else:
            most = max(map(len, alts))
            self.b.spend(len(alts) * most)
            out = [tuple(f for alt in alts if alt for f in alt[n % len(alt)]) for n in range(most)]
            tail = [f for alt in alts[1:] for fields in alt for f in fields]
            out += [(*head, *tail) for head in alts[0]]
        return [list(c) for c in dict.fromkeys(out)]

    def each(self, commands: list, env: _Env, stdin: Optional[str]) -> str:
        """Run alternatives of one command; afterwards the state may be that of any of them."""
        commands = [c for c in commands if c]
        if len(commands) == 1:
            return self.run(commands[0], env, stdin)
        if not commands:
            return ""
        outs, ends = [], []
        for argv in commands:
            e = env.fork()
            e.sure = env.sure
            outs.append(self.run(argv, e, stdin))
            if e.broken:
                self.may_fail(env, e.broken)
            ends.append(e)
        alive = [e for e in ends if not e.dead]
        env.dead = "" if alive else ends[0].dead
        first, *more = alive or ends[:1]
        env.vars, env.cwds, env.old, env.pos = first.vars, first.cwds, first.old, first.pos
        env.owned = first.owned = False
        for e in more:
            self.absorb(env, e)
        if len(env.cwds) > MAX_DIRS:
            raise _Limit(f"more than {MAX_DIRS} possible working directories")
        env.sure = False
        return "".join(dict.fromkeys(outs))

    def assign(self, m, word: list, env: _Env) -> None:
        rest = [("lit", word[0][1][m.end():], False), *word[1:]]
        vals = self.value(rest, env)
        old = self.var(m.group(1), env)
        if m.group(2):
            sep = _ARR if any(p[0] == "arr" for p in word) else ""
            self.b.spend(len(old) * len(vals) * (1 + sum(map(len, old)) // 64))
            vals = tuple(o + sep + v for o in old for v in vals)
        elif _LB in m.group(0):
            vals = tuple(o + _ARR + v for o in old for v in vals)
        env.set(m.group(1), vals)

    def text(self, text: str, env: _Env, stdin: Optional[str] = None, soft: bool = False,
             pos: Optional[list] = None) -> str:
        """Run text as shell commands."""
        if text.strip(_UNK + " \n") == "":
            return _UNK
        held, was = env.pos, self.soft
        self.soft = was or soft
        self.b.enter()
        if pos is not None:
            env.pos = tuple((p,) for p in pos)
        out = self.script(_Parser(text, self.b).script(), env, stdin)
        if pos is not None:
            env.pos = held
        self.b.leave()
        self.soft = was
        return out

    # commands
    def run(self, argv: list, env: _Env, stdin: Optional[str]) -> str:
        self.b.spend(1 + len(argv))
        self.b.enter()
        try:
            return self.command(argv, env, stdin)
        finally:
            self.b.leave()

    def command(self, argv: list, env: _Env, stdin: Optional[str]) -> str:
        full = _plain(argv[0])
        name = os.path.basename(full) or full
        args = argv[1:]
        if full in self.aliases and self.active.count("alias " + full) < 1:
            self.active.append("alias " + full)
            tail = "".join(" " + _quote(a) for a in args)
            out = "".join(self.text(t + tail, env, stdin) for t in self.aliases[full])
            self.active.pop()
            return out
        if full in self.funcs:
            if self.active.count(full) >= 3:
                return _UNK
            held, env.pos, out = env.pos, tuple((a,) for a in args), ""
            self.active.append(full)
            self.called.add(full)
            self.leaves["return"].append([])
            for body in list(self.funcs[full]):
                out += self.node(body, env, stdin)
            self.active.pop()
            for _, e in self.leaves["return"].pop():
                self.absorb(env, e)
            env.pos, env.dead = held, "" if env.dead == "return" else env.dead
            return out
        method = _BUILTINS.get(name)
        if method:
            return method(self, name, args, env, stdin)
        env.sure = False
        if name in SHELLS:
            return self.shell(args, env, stdin)
        if name in _WRAPPERS:
            return self.wrapper(name, args, env, stdin)
        if _INTERPRETER.match(name):
            return self.interpreter(name, args, env, stdin)
        if name in _RUNNERS:
            for i, a in enumerate(args):
                if _plain(a) in ("run", "exec", "x", "dlx", "--"):
                    rest = [x for x in args[i + 1:]]
                    while rest and rest[0].startswith("-"):
                        rest.pop(0)
                    if rest:
                        self.run(rest, env, stdin)
                    break
        if self.soft and name not in _SCANNERS:
            return _UNK
        if name in SEARCHERS or name in GREPS:
            self.search(name, args, env, stdin)
        elif name not in METADATA_CMDS and name not in _NO_PATHS:
            self.generic(name, args, env, stdin)
        if name in _FILTERS:
            got = [self.read_file(a, env) for a in args if not a.startswith("-")
                   and self.file_key(a, env) in self.files]
            if name == "tee":
                for a in args:
                    if not a.startswith("-"):
                        self.write_file(a, env, stdin or "")
            text = "".join(got) + (stdin or "") if got or stdin else _UNK
            pair = [_unescape(_plain(a)) for a in args if not a.startswith("-")] if name == "tr" else []
            if len(pair) == 2 and len(pair[0]) == len(pair[1]) == 1:
                text = text.replace(*pair)
            return text
        if name == "git" and "--show-toplevel" in args:
            return "\n".join(map(_toplevel, env.cwds)) + "\n"
        return _UNK

    def generic(self, name: str, args: list, env: _Env, stdin: Optional[str]) -> None:
        """Any command not known to be harmless: every argument may be read, and recursively."""
        single = name in SINGLE_PATH_CMDS or name in ("tee", "bat", "batcat")
        skip = set(_TEXT_OPTS.get(name, "").split())
        script = name in ("sed", "gsed", "awk", "gawk", "mawk", "nawk", "jq", "yq")
        if script and any(re.match(r"-(?:[a-zA-Z]*[ef]$|-expression|-file|-from-file)", a) and
                          not (name in ("jq", "yq") and a in ("-e",)) for a in args):
            script = False
        if name in ("git", "tar", "make", "gmake", "ninja", "bsdtar", "gtar"):
            for i, a in enumerate(args):
                folder = args[i + 1] if a in ("-C", "--directory") and i + 1 < len(args) else \
                    a.split("=", 1)[1] if a.startswith("--directory=") else \
                    a[2:] if a.startswith("-C") and len(a) > 2 else ""
                if folder:
                    env = env.fork()
                    found = tuple(p for p, _ in self.resolve(folder, env))
                    if name == "git":
                        env.cwds = found
                    else:
                        env.cwds = _join(env.cwds, found)
        if name == "git" and "grep" in args and "--no-index" in args:
            self.scan_cwd(env)
        dest = -1
        if name in ("cp", "mv", "install", "ln", "rsync", "scp", "gcp", "ditto") and \
                not any(a.startswith(("-t", "--target-directory")) for a in args):
            ops = [i for i, a in enumerate(args) if not a.startswith("-") and not (
                i and _plain(args[i - 1]) in skip)]
            dest = ops[-1] if len(ops) > 1 else -1
        if stdin and (name in ("cpio", "pax", "parallel") or any(
                a in ("-", "-@") or a.endswith("from=-") for a in args)) and name not in _FILTERS:
            self.marked(stdin)
        nested = False
        i = 0
        while i < len(args):
            a = args[i]
            p = _plain(a) if len(a) < 256 else a
            nxt = args[i + 1] if i + 1 < len(args) else ""
            opt, eq, val = p.partition("=")
            if opt in _LIST_OPTS and (nxt or eq):
                if name not in ("tee", "sort", "wc", "git"):
                    self.marked(self.read_file(val if eq else nxt, env))
            if name in ("git", "gh") and re.fullmatch(r"-[a-zA-Z]*m", p) or p in skip:
                i += 2
                continue
            if name == "git" and p.startswith(":") or eq and p[-2:] == "=/" and name not in _COPIERS or \
                    name in ("rsync", "scp") and re.match(
                        r"(?!localhost:|127\.)(?:[\w.-]+@)?[\w.-]+:", p):
                i += 1                     # a pathspec, a base URL or prefix, a path on another host
                continue
            if eq and opt in skip or len(p) > 2 and p[0] == "-" and p[1] != "-" and p[:2] in skip \
                    or name in ("git", "gh") and p.startswith("-m"):
                i += 1
                continue
            if re.fullmatch(r"-[a-zA-Z]{2,}", p) and "-" + p[-1] in skip:   # paste -sd /
                i += 2
                continue
            if name in ("jq", "yq") and p in ("--arg", "--argjson"):
                i += 3
                continue
            if script and not p.startswith("-"):
                script = False
                if "awk" in name and ("system" in a or "|" in a or "getline" in a):
                    self.strings(a, env)
                i += 1
                continue
            base = os.path.basename(p)
            if not nested and name not in _DATA and (base in SHELLS or base in _WRAPPERS and
                                                     base != "-" or _INTERPRETER.match(base)
                                                     or base in ("env", "xargs", "eval")):
                nested = True
                self.run(args[i:], env.fork(), stdin)
            if p.startswith("-") and p != "-":
                if not eq:
                    m = re.match(r"-+[A-Za-z]([/~].*)", a, re.S)
                    if m:
                        self.operand(m.group(1), env, not single)
                else:
                    self.operand(a.partition("=")[2], env, not single)
                    self.marked(a)
            elif p != "-":
                self.operand(a, env, not single and i != dest)
            i += 1
        if stdin and name not in _DATA and not self.soft and not single:
            self.text(stdin, env.fork(), None, soft=True)

    def search(self, name: str, args: list, env: _Env, stdin: Optional[str]) -> None:
        """grep, rg, ag, ack: the first operand is the pattern; rg-like tools default to the cwd."""
        family = "grep" if name in GREPS else "rg" if name in ("rg", "rga", "ugrep", "ug") else \
            "ag" if name == "ag" else "ack"
        letters = _SEARCH_LETTERS[family]
        recursive = family != "grep" or name == "rgrep"
        pattern, files, operands, ended, i = False, False, [], False, 0
        while i < len(args):
            a = args[i]
            p = _plain(a) if len(a) < 256 else a
            i += 1
            if ended or not p.startswith("-") or p == "-":
                operands.append(a)
                continue
            if p == "--":
                ended = True
                continue
            if p.startswith("--"):
                opt, eq, val = a.partition("=")
                opt = _plain(opt)
                if opt in ("--version", "--help", "--type-list", "--help-types"):
                    return
                if opt.startswith(("--recurs", "--dereference-r")):
                    recursive = True
                if opt in ("--files", "--files-with-type"):
                    files = True
                if not eq and i < len(args) and (
                        opt in _SEARCH_LONG or opt == "--color" and name in ("rg", "rga")) and (
                        opt != "--context" or re.fullmatch(rf"\d+|.*{_UNK}.*", args[i], re.S)):
                    val = args[i]
                    i += 1
                if opt == "--directories" and _plain(val).startswith("rec"):
                    recursive = True
                if opt in ("--regexp", "--file"):
                    pattern = True
                if opt == "--file":
                    self.operand(val, env, False)
                elif opt not in _SEARCH_LONG and opt != "--color" and val:
                    self.operand(val, env, True)
                continue
            if family != "grep" and p in ("-V", "-h"):
                return
            for j in range(1, len(p)):
                c = p[j]
                if c in "rR" and family == "grep":
                    recursive = True
                if c in "ef" and (family in ("grep", "rg")):
                    pattern = True
                if c in "gf" and family in ("ag", "ack"):
                    files = True
                if c in letters:
                    val = a[j + 1:]
                    if not val and i < len(args) and (
                            c not in "ABCm" or re.fullmatch(rf"\d+|.*{_UNK}.*", args[i], re.S)):
                        val = args[i]
                        i += 1
                    if c == "d" and _plain(val).startswith("rec"):
                        recursive = True
                    if c == "f":
                        self.operand(val, env, False)
                    break
        if not pattern and not files and operands:
            operands = operands[1:]
        named = False
        for o in operands:
            if o == "-":
                named = True
                continue
            self.operand(o, env, True)
            named = named or bool(_GLOB_CHARS.search(o)) or _MARK in o or any(
                os.path.exists(p) for p, _ in self.resolve(o, env))
        if recursive and not named and (stdin is None or family == "grep"):
            self.scan_cwd(env)

    def shell(self, args: list, env: _Env, stdin: Optional[str]) -> str:
        env = env.fork()
        i, code = 0, False
        while i < len(args) and args[i][:1] in ("-", "+") and len(args[i]) > 1:
            a = _plain(args[i])
            i += 1
            if a == "--":
                break
            if a.startswith("--"):
                i += a in ("--rcfile", "--init-file")
                continue
            code = code or "c" in a[1:]
            if a[-1] in "oO":
                i += 1
            if "s" in a[1:] and not code:
                return self.text(stdin or "", env, None, pos=args[i:])
        rest = args[i:]
        if code:
            if len(rest) > 1:
                env.set("0", (rest[1],))
            return self.text(rest[0], env, stdin, pos=rest[2:]) if rest else ""
        if not rest or rest[0] in ("-", "/dev/stdin", "/dev/fd/0"):
            return self.text(stdin or "", env, None, pos=rest[1:])
        self.operand(rest[0], env, False)
        out = self.text(self.read_file(rest[0], env), env, stdin, pos=rest[1:])
        for a in rest[1:]:
            self.operand(a, env, True)
        return out

    def wrapper(self, name: str, args: list, env: _Env, stdin: Optional[str]) -> str:
        opts, skip = _WRAPPERS[name]
        values, i = opts.split(), 0
        if name in ("command", "builtin") and args and re.match(r"-[vV]", args[0]):
            return "\n".join(args[1:]) + "\n"
        if name == "script" and "-c" in args[:-1]:
            return self.text(args[args.index("-c") + 1], env.fork(), stdin)
        if name == "entr":
            self.marked(stdin)
        while i < len(args):
            a = _plain(args[i])
            if a == "--":
                i += 1
                break
            if a.startswith("-") and len(a) > 1:
                if name == "flock" and a == "-c":
                    break
                if a in ("-D", "--chdir") and name == "sudo" and i + 1 < len(args):
                    env = env.fork()
                    env.cwds = tuple(p for p, _ in self.resolve(args[i + 1], env))
                i += 2 if a in values else 1
            elif re.match(r"\w+=", a) and name in ("sudo", "doas"):
                env = env.fork()
                env.set(a.partition("=")[0], (a.partition("=")[2],))
                i += 1
            elif skip:
                skip -= 1
                i += 1
            else:
                break
        rest = args[i:]
        if name == "flock":
            if rest and _plain(rest[0]) == "-c":
                return self.text(" ".join(rest[1:]), env.fork(), stdin)
        if not rest:
            if name in ("sudo", "doas") and re.search(r"(?:^| )-\w*[si]", " ".join(args)):
                return self.text(stdin or "", env.fork())
            return ""
        return self.run(rest, env, stdin)

    def interpreter(self, name: str, args: list, env: _Env, stdin: Optional[str]) -> str:
        codes, rest, i = [], [], 0
        if name.startswith("deno") and args and _plain(args[0]) == "eval":
            args = ["-e", *[a for a in args[1:] if not a.startswith("-")]]
        letters = "c" if re.match(r"(?:i?python|pypy)", name) else "eErp" if name[0] in "nbd" \
            else "eE" if not name.startswith("php") else "rBE"
        module = False
        while i < len(args):
            a = _plain(args[i])
            i += 1
            if rest or not a.startswith("-") or a == "-":
                rest.append(args[i - 1])
                continue
            if a.startswith("--"):
                if a in ("--eval", "--print") and i < len(args):
                    codes.append(args[i])
                    i += 1
                elif a.startswith("--eval="):
                    codes.append(a[7:])
                continue
            hit = re.match(rf"-[A-Za-z0-9.]*?[{letters}](.*)", a, re.S)
            if letters == "c" and a.startswith("-m"):
                module = True
                i += a == "-m"
                rest += args[i:]
                break
            if hit and not re.match(r"-[IMmiCxWX].*", a):
                got = hit.group(1)
                if not got and i < len(args):
                    got = args[i]
                    i += 1
                codes.append(got)
                if letters == "c":
                    rest += args[i:]
                    break
            elif letters == "c" and a in ("-W", "-X"):
                i += 1
        if not codes and not module:
            if not rest or rest[0] in ("-", "/dev/stdin"):
                codes, rest = [stdin or ""], rest[1:]
            else:
                codes = [self.read_file(rest[0], env)]
                self.operand(rest[0], env, False)
                rest = rest[1:]
        walks = False
        for c in codes:
            walks = self.code(_program(_plain(c)) if letters == "c" else _plain(c), env) or walks
            if stdin and _MARK in stdin and re.search(r"open\s*\(|readFile|read_text|read_bytes|<", c):
                self.marked(stdin)
        for a in rest:
            if not a.startswith("-"):
                self.operand(a, env, not codes or codes == [_UNK] or walks or module or
                             name[:4] in ("perl", "ruby"))
            elif "=" in a:
                val = a.partition("=")[2]
                if val != "/":             # --base=/ is a URL prefix
                    self.operand(val, env, True)
        return _UNK

    def code(self, text: str, env: _Env) -> bool:
        """Program text: a recursive walk or a search tool together with a directory above a store.
        Paths the program builds at run time are residual r1."""
        self.b.spend(len(text) // 4)
        self.marked(text)
        walks = bool(_WALKERS.search(text))
        process = bool(_PROCESS.search(text))
        lists = bool(_LISTERS.search(text))
        reads = lists and bool(_READERS.search(text))
        roots, parts = [], []
        for m in _HOME_EXPR.finditer(text):
            path, end = str(HOME), m.end()
            while True:
                j = _JOINED.match(text, end)
                if not j:
                    break
                path, end = path + "/" + j.group(2).strip("/"), j.end()
            roots.append(path)
        for start, end, lit in _literals(text, self.b):
            before = text[max(0, start - 80):start]
            self.b.spend(1 + len(lit) // 16)
            if process and _WS.search(lit):
                self.text(_unescape(lit), env.fork(), None, soft=not _CALLED.search(before))
            tail = re.sub(r"^\{[^{}]*\}", "", lit)   # f"{base}/*/x" adds to a base like base + "/*/x"
            if tail and len(tail) <= 4096 and not _WS.search(tail) and (
                    lists and re.search(r"[*?\[]", tail) or tail[0] == "/" and (
                        tail != lit or re.search(r"\+\s*$", before))):
                parts.append(tail)
            if lit[:1] not in ("/", "~") and lit not in (".", ".."):
                continue
            if _TEXT_AFTER.match(text, end) or _TEXT_BEFORE.search(before) and not \
                    re.search(r"\bfor\s+[\w, ()]+\s+in\s*[\[(]?\s*$", before) or \
                    _WS.search(lit) or len(lit) > 4096:
                continue
            if lit[0] == "~":
                user, slash, tail = lit[1:].partition("/")
                if user and user != _user():
                    continue
                lit = str(HOME) + slash + tail
            while re.search(r"(?:path|Path|File)\.join\(\s*$", before) and (
                    j := _JOINED.match(text, end)):
                lit, end = lit.rstrip("/") + "/" + j.group(2).strip("/"), j.end()
            roots.append(lit)
        roots, parts = list(dict.fromkeys(roots)), list(dict.fromkeys(parts))
        stores = {_fold(real) for _, real in self.roots}
        for r in roots:
            for path, forced in self.resolve(r.translate(_GLOB_ACTIVE), env):
                self.add(path, walks or forced or reads and _fold(path) in stores)
        for part in parts:                 # a path joined from pieces: every base with every piece
            for base in [*roots, *([] if part[0] == "/" else [""])]:
                for path, forced in self.resolve(
                        (base + "/" * bool(base) + part).translate(_GLOB_ACTIVE), env):
                    self.add(path, walks or forced)
        return walks or process

    def strings(self, text: str, env: _Env) -> None:
        for _, _, lit in _literals(text, self.b):
            self.text(_unescape(lit), env.fork(), None, soft=True)

    # builtins and commands with their own argument grammar; each is (name, args, env, stdin) -> output
    def do_echo(self, name, args, env, stdin):
        if name == "printf":
            if args and args[0] == "-v" and len(args) > 2:
                env.set(_plain(args[1]), (self.printf(args[2:]),))
                return ""
            return self.printf(args)
        flags = ""
        while args and re.fullmatch(r"-[neErlP]+", args[0]):
            flags += args[0]
            args = args[1:]
        out = " ".join(args)
        return _unescape(out) + "\n"

    def printf(self, args: list) -> str:
        args = args[1:] if args[:1] == ["--"] else args
        if not args:
            return ""
        parts = re.split(r"%[-+ #0-9.*]*[a-zA-Z]", _unescape(args[0]).replace("%%", "%\ue00e"))
        rest, out = args[1:], []
        while True:
            for k, piece in enumerate(parts):
                out.append(piece)
                if k < len(parts) - 1:
                    out.append(_unescape(rest.pop(0)) if rest and len(rest) < 64 else
                               " ".join(rest))
                    if len(rest) >= 64:
                        rest = []
            if not rest or len(parts) == 1:
                break
        return "".join(out).replace("%\ue00e", "%")

    def do_text(self, name, args, env, stdin):
        env.sure = False
        ops = [a for a in args if not a.startswith("-")]
        if name == "pwd":
            return "\n".join(env.cwds) + "\n"
        if name == "dirname":
            return "\n".join(os.path.dirname(a.rstrip("/")) or ("/" if a[:1] == "/" else ".")
                             for a in ops) + "\n"
        if name == "basename":
            return "\n".join(os.path.basename(a.rstrip("/")) for a in ops[:1]) + "\n"
        return "\n".join(p for a in ops for p, _ in self.resolve(a, env)) + "\n"

    def do_cd(self, name, args, env, stdin):
        before = env.fork()
        args = [a for a in args if not re.fullmatch(r"-[LPeqs@]+|--|-n", a)]
        if name == "popd":
            env.cwds, env.old = _join(env.cwds, env.old), _join(env.old, env.cwds)
            return ""
        target = args[-1:] or ([_UNK] if name == "pushd" else list(self.homes(env)))
        if name == "pushd" and not args:
            new = env.old
        elif target == ["-"]:
            new = env.old
        else:
            new = ()
            for t in target:
                self.marked(t)
                t = t if t[:1] in ("/", _UNK) or "/" in t or not t.startswith("-") else _UNK
                if _GLOB_CHARS.search(t):
                    new += tuple(p for p, _ in self.resolve(t, env))
                else:
                    new += tuple(os.path.normpath(t if t[:1] == "/" else c + "/" + t)
                                 for c in (env.cwds if t[:1] != "/" else ("/",)) if t)
        new = tuple(dict.fromkeys(new))
        for p in new:
            self.b.spend(2 + len(p) // 64)
            self.add(_real(p) if len(p) < 4096 else p, False)
        if len(new) + len(env.cwds) > MAX_DIRS:
            raise _Limit(f"more than {MAX_DIRS} possible working directories")
        if not (env.sure and new and all(os.path.isdir(p) for p in new)):
            self.may_fail(env, before)
        env.old = _join(env.old, before.cwds)
        env.cwds = new
        return ""

    def do_eval(self, name, args, env, stdin):
        env.sure = False
        if name == "trap":
            return self.text(args[0], env.fork(), None) if len(args) > 1 else ""
        if name in ("watch", "hyperfine"):
            args = [a for a in args if not re.fullmatch(r"-.*|[\d.]+", a)]
            for a in args if name == "hyperfine" else [" ".join(args)]:
                self.text(a, env.fork(), stdin)
            return _UNK
        return self.text(" ".join(args), env, stdin)

    def do_source(self, name, args, env, stdin):
        env.sure = False
        if not args:
            return ""
        if args[0] in ("/dev/stdin", "-"):
            return self.text(stdin or "", env)
        self.operand(args[0], env, False)
        return self.text(self.read_file(args[0], env), env, stdin, pos=args[1:] or None)

    def do_env(self, name, args, env, stdin):
        env, i = env.fork(), 0
        while i < len(args):
            a = _plain(args[i])
            i += 1
            m = re.match(r"(\w+)=(.*)", args[i - 1], re.S)
            if m:
                env.set(m.group(1), (_plain(m.group(2)),))
            elif a in ("-S", "--split-string") and i < len(args) or re.match(r"-\w*S.|--split-s\S*=", a):
                text = args[i] if a in ("-S", "--split-string") else re.sub(
                    r"^-\w*?S|^--split-string=", "", args[i - 1])
                rest = args[i + 1:] if a in ("-S", "--split-string") else args[i:]
                return self.text(text + "".join(" " + _quote(r) for r in rest), env, stdin)
            elif a in ("-C", "--chdir", "-u", "--unset", "-P") and i < len(args):
                if a in ("-C", "--chdir"):
                    env.cwds = tuple(p for p, _ in self.resolve(args[i], env))
                i += 1
            elif a.startswith("--chdir="):
                env.cwds = tuple(p for p, _ in self.resolve(args[i - 1][8:], env))
            elif not a.startswith("-"):
                return self.run(args[i - 1:], env, stdin)
        return _UNK

    def do_su(self, name, args, env, stdin):
        if "-c" in args[:-1]:
            return self.text(args[args.index("-c") + 1], env.fork(), stdin)
        return self.text(stdin or "", env.fork())

    def do_xargs(self, name, args, env, stdin):
        env = env.fork()
        i, holder, source = 0, "{}" if name == "parallel" else "", stdin
        values = {"-n", "-P", "-L", "-s", "-d", "-E", "-R", "-S", "-j", "--max-args", "--max-procs",
                  "--delimiter", "--max-lines", "--jobs", "--colsep", "-C", "-N"}
        while i < len(args) and args[i].startswith("-"):
            a = _plain(args[i])
            i += 1
            if a in ("-I", "-J", "--replace", "-i") and i < len(args):
                if a in ("-i", "--replace"):
                    holder = "{}"
                else:
                    holder = _plain(args[i])
                    i += 1
            elif a[:2] in ("-I", "-J") or a.startswith("--replace="):
                holder = a[2:] if a[1] != "-" else a[10:]
            elif a in ("-a", "--arg-file") and i < len(args) or a.startswith("--arg-file=") or \
                    re.match(r"-a.", a):
                got = args[i] if a in ("-a", "--arg-file") else args[i - 1][
                    11 if a[1] == "-" else 2:]
                i += a in ("-a", "--arg-file")
                self.operand(got, env, False)
                source = self.read_file(got, env)
            elif a in values:
                i += 1
        cmd = args[i:]
        items = [x for x in re.split(r"[\s\0'\"]+", source or "") if x] or [_UNK]
        if name == "parallel":
            cut = next((k for k, a in enumerate(cmd) if re.match(r":::+", a)), None)
            if cut is not None:
                items = [a for a in cmd[cut:] if not a.startswith(":::")] or [_UNK]
                cmd = cmd[:cut]
            if not cmd:
                return "".join(self.text(x, env.fork()) for x in (source or "").split("\n"))
            whole = " ".join(cmd)
            if "{" not in _plain(whole):
                whole += " {}"
            for item in dict.fromkeys(items):
                self.b.spend(1 + len(whole) // 16)
                self.text(re.sub(r"\{[/.#%]*\}", lambda m: item, _plain(whole)), env.fork(), "")
            return _UNK
        if not cmd:
            return " ".join(items) + "\n"
        if holder:
            out = []
            for item in dict.fromkeys(items):
                self.b.spend(sum(map(len, cmd)) // 16)
                out.append(self.run([cmd[0].replace(holder, item)] + [
                    _plain(c).replace(holder, item) if holder in _plain(c) else c
                    for c in cmd[1:]], env, None))
            return "".join(out)
        items = list(dict.fromkeys(items))
        out = self.run(cmd + items, env, None)
        if os.path.basename(_plain(cmd[0])) in SHELLS:      # -n1: each item may be the first
            for item in items[1:]:
                out += self.run([*cmd, item], env, None)
        return out

    def do_read(self, name, args, env, stdin):
        env.sure = False
        names = []
        i = 0
        while i < len(args):
            a = _plain(args[i])
            if a.startswith("-"):
                i += 1 if not re.search(r"[dnNptuiOsCc]$", a) or a.endswith("s") else 2
                if a.endswith("a") and i < len(args):
                    continue
                continue
            names.append(a)
            i += 1
        text = _UNK if stdin is None else stdin
        lines = [x for x in text.split("\n") if x] or [""]
        if name in ("mapfile", "readarray"):
            env.set(names[0] if names else "MAPFILE", (_ARR.join(lines),))
            return ""
        vals = dict.fromkeys(lines)
        for x in lines:
            vals.update(dict.fromkeys(self.separated(x, env).split()))
        self.b.spend(len(vals))
        for n in names or ["REPLY"]:
            env.set(n, tuple(vals))
        return ""

    def do_set(self, name, args, env, stdin):
        if name == "shift":
            if self.loops:
                every = tuple(dict.fromkeys(v for p in env.pos for v in p))
                env.pos = tuple(every for _ in env.pos)
            else:
                n = int(args[0]) if args and args[0].isdigit() else 1
                env.pos = env.pos[n:]
        elif name == "set":
            if "--" in args:
                env.pos = tuple((a,) for a in args[args.index("--") + 1:])
            elif args and not args[0].startswith(("-", "+")):
                env.pos = tuple((a,) for a in args)
        elif name == "unset":
            for a in args:
                if not a.startswith("-"):
                    env.set(_plain(a), ("",))
        if name in ("shopt", "setopt", "set") and re.search(r"dot_?glob|glob_?dots",
                                                           " ".join(args), re.I):
            self.dots = True
        return ""

    def do_alias(self, name, args, env, stdin):
        if name == "hash":
            if "-p" in args and len(args) > args.index("-p") + 2:
                k = args.index("-p")
                self.aliases.setdefault(_plain(args[k + 2]), []).append(_quote(args[k + 1]))
            return ""
        for a in args:
            k, eq, v = a.partition("=")
            if eq:
                self.aliases.setdefault(_plain(k), []).append(_plain(v))
        return ""

    def do_leave(self, name, args, env, stdin):
        if name == "exit":
            env.dead = name
            return ""
        kind = name if name == "return" else "loop"
        if self.leaves[kind]:              # the shell goes on after the loop or call in this state
            for left in self.leaves[kind][-1:] if kind == "return" or not args else self.leaves[kind]:
                left.append((name, env.fork()))      # break 2 and continue 2 reach the outer loops
            env.dead = kind
        return ""

    def do_find(self, name, args, env, stdin):
        env.sure = False
        roots, i = [], 0
        while i < len(args):
            a = _plain(args[i])
            if a in ("-f", "-D") and i + 1 < len(args):
                roots += [args[i + 1]] if a == "-f" else []
                i += 2
            elif re.fullmatch(r"-[HLPEXdsx]+|-O\d?|--", a):
                i += 1
            elif a[:1] in ("-", "(", "!") or a in (")", ","):
                break
            else:
                roots.append(args[i])
                i += 1
        roots = roots or list(env.cwds)
        tests = [_plain(a) for a in args[i:]]
        if "-files0-from" in tests[:-1]:
            k = tests.index("-files0-from")
            roots = [x for x in re.split(r"[\s\0]+", (stdin or "") if tests[k + 1] == "-" else
                                         self.read_file(tests[k + 1], env)) if x]
        listed = self.found(roots, env, self.narrowed(roots, tests, env))
        k = 0
        while k < len(tests):
            if tests[k] in ("-exec", "-execdir", "-ok", "-okdir"):
                end = k + 1
                while end < len(tests) and tests[end] != ";" and not (
                        tests[end] == "+" and tests[end - 1] == "{}"):
                    end += 1
                tail = args[i + k + 1:i + end]
                for item in listed.split("\n")[:-1] if tail else ():
                    self.b.spend(len(tail))
                    self.run([_plain(t).replace("{}", item) if "{}" in _plain(t) else t
                              for t in tail], env.fork(), "")
                k = end
            elif re.match(r"-(?:fprint|fls)", tests[k]) and k + 1 < len(tests):
                self.write_file(args[i + k + 1], env, listed)
            k += 1
        return listed

    def narrowed(self, roots: list, tests: list, env: _Env) -> bool:
        """Whether find's own tests keep every store file out of its output."""
        # Each alternative (-o) narrows only by what stands before its first action; the command of
        # -exec is no test, and a negated test requires nothing.
        alts, k = [{"names": [], "files": False}], 0
        acted, depth = False, None
        while k < len(tests):
            t, nxt = tests[k], tests[k + 1] if k + 1 < len(tests) else ""
            if t == "," or t in ("!", "-not") and nxt in ("(", "!", "-not"):
                return False
            if t in ("-o", "-or"):
                alts.append({"names": [], "files": False})
                acted = False
            elif t in ("!", "-not"):
                k += 2 if nxt in _FIND_VALUES else 1
            elif t in ("-exec", "-execdir", "-ok", "-okdir"):
                acted, k = True, k + 1
                while k < len(tests) and tests[k] != ";" and not (
                        tests[k] == "+" and tests[k - 1] == "{}"):
                    k += 1
            elif re.match(r"-(?:f?print|f?ls$|delete$)", t):
                acted = True
            elif t == "-maxdepth" and nxt.isdigit():
                depth = int(nxt)
            elif t in ("-name", "-iname") and not acted:
                alts[-1]["names"].append(nxt)
            elif t == "-type" and nxt == "f" and not acted:
                alts[-1]["files"] = True
            k += 2 if t in _FIND_VALUES else 1
        if depth is not None and all(a["files"] for a in alts):
            real = [_fold(p).rstrip("/") + "/" for r in roots for p, _ in self.resolve(r, env)]
            if real and not any(_under(_fold(s), r.rstrip("/") or "/") and
                                _fold(s)[len(r):].count("/") + 1 < depth or _under(r, _fold(s))
                                for r in real for _, s in self.roots):
                return True
        return all(any(self.foreign(n, a["files"]) for n in a["names"]) for a in alts)

    def foreign(self, name: str, files: bool = False) -> bool:
        """A file name pattern that no store entry has; files: only regular files are listed."""
        if _UNK in name or "/" in name or "[" in name.rpartition(".")[2]:
            return False
        tokens = _glob_tokens(_fold(name).translate(_GLOB_ACTIVE))
        if any(_glob_match(tokens, c, True) for comps, _ in self.roots for c in comps):
            return False
        m = re.search(r"\.([A-Za-z0-9]+)$", name)
        if m and not re.search(r"[*?\[\\]", name):   # one exact name, such as AGENTS.md
            return m.group(1).lower() not in _STORE_EXT or name.lower() in _KNOWN_FILES
        if m:
            return m.group(1).lower() not in _STORE_EXT
        # stores hold directories with plain names (tool-results, subagents, memory, ...)
        return name.lower() in _KNOWN_NAMES or files and bool(re.fullmatch(r"[A-Za-z_][\w.-]*", name))

    def do_fd(self, name, args, env, stdin):
        env.sure = False
        ops, tail, ext, i = [], None, [], 0
        while i < len(args):
            a = _plain(args[i])
            i += 1
            if a.startswith(("--base-directory=", "--search-path=")):
                ops += ([] if ops else [""]) + [args[i - 1].partition("=")[2]]
                continue
            if a in ("-x", "-X", "--exec", "--exec-batch"):
                tail = args[i:]
                if not ops:                # fd hands the rest to the command, the caller may not know
                    for t in tail[1:]:
                        self.operand(t, env, True)
                break
            if a in ("-e", "--extension") and i < len(args):
                ext.append(_plain(args[i]))
                i += 1
            elif a in ("-C", "--base-directory", "--search-path") and i < len(args):
                ops += ([] if ops else [""]) + [args[i]]
                i += 1
            elif a in ("-t", "-d", "-E", "-g", "--type", "--max-depth", "--exclude", "-j", "-S",
                       "-c", "--changed-within") and i < len(args) and a != "-g":
                i += 1
            elif not a.startswith("-"):
                ops.append(args[i - 1])
        roots = ops[1:] or list(env.cwds)
        narrow = bool(ext) and not {e.lower().lstrip(".") for e in ext} & _STORE_EXT
        listed = self.found(roots, env, narrow)
        if tail:
            tail = tail[:next((k for k, t in enumerate(tail) if t == ";"), len(tail))]
            if not any("{" in _plain(t) for t in tail):
                tail = [*tail, "{}"]
            for item in listed.split("\n")[:-1]:
                self.run([re.sub(r"\{[/.]*\}", lambda m: item, _plain(t)) if "{" in _plain(t) else t
                          for t in tail], env.fork(), "")
        return listed

    def do_list(self, name, args, env, stdin):
        env.sure = False
        ops = [a for a in args if not a.startswith("-")]
        flags = "".join(_plain(a) for a in args if re.match(r"-\w", a))
        if name in ("locate", "plocate", "mdfind"):
            return self.found(["/"], env, bool(ops) and self.foreign(_plain(ops[-1])))
        if name in _LS:
            if "d" in flags:
                return "\n".join(ops) + "\n"
            if "R" not in flags and "--recursive" not in args and not (
                    name not in ("ls", "gls") and ("T" in flags or "--tree" in args)):
                inside = [a for a in ops or env.cwds if any(
                    _under(_fold(p), _fold(r)) for p, _ in self.resolve(a, env)
                    for _, r in self.roots)]
                if not ops:                # names without a folder: read back, they mean this one
                    inside = [c for c in env.cwds if self.near(_real(c))]
                return self.found(inside, env, False) if inside else \
                    "\n".join(o for o in ops if _GLOB_CHARS.search(o)) + "\n" + _UNK + "\n"
        return self.found(ops or list(env.cwds), env, False)

    def do_ssh(self, name, args, env, stdin):
        env.sure = False
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if re.fullmatch(r"-[bcDEeFIiJLlmOopQRSWwB]", args[i]) else 1
        host = _plain(args[i]).rpartition("@")[2].lower() if i < len(args) else ""
        if host in ("localhost", "127.0.0.1", "::1", os.uname().nodename.lower()):
            return self.text(" ".join(args[i + 1:]) or stdin or "", env.fork(), stdin)
        return _UNK

    def do_container(self, name, args, env, stdin):
        env.sure = False
        words = [_plain(a) for a in args]
        for k, a in enumerate(words):
            if a in ("-v", "--volume", "--mount") and k + 1 < len(args):
                self.operand(args[k + 1], env, True)
            elif a.startswith(("--volume=", "--mount=", "-v/", "-v~")):
                self.operand(args[k].partition("=")[2] or args[k][2:], env, True)
        verb = next((w for w in words if not w.startswith("-")), "")
        if verb in ("cp", "build", "buildx"):
            for a in args[words.index(verb) + 1:]:
                if not a.startswith("-"):
                    self.operand(a, env, True)
        return _UNK

    def do_tmux(self, name, args, env, stdin):
        """tmux and screen run their last arguments as a command, or as one shell text."""
        env.sure = False
        env = env.fork()
        for k, a in enumerate(args):
            if _plain(a) == "-c" and k + 1 < len(args):
                env.cwds = _join(env.cwds, tuple(p for p, _ in self.resolve(args[k + 1], env)))
        for k, a in enumerate(args):
            if _WS.search(a):
                self.text(a, env.fork(), None)
            elif os.path.basename(_plain(a)) in _SCANNERS | SHELLS:
                self.run(args[k:], env.fork(), None)
                break
        return _UNK

    def do_mktemp(self, name, args, env, stdin):
        return f"/tmp/mktemp.{_UNK}\n"


_RUNS = re.compile(r"\b(?:system|popen\w*|subprocess|exec|eval|(?<!re\.)compile|spawn\w*|exec[lv]\w*|check_\w+"
                   r"|run|call|getattr|getoutput|import_module|__import__|runpy)\b", re.I)


def _program(text: str) -> str:
    """Python source without the strings that are only data (text it edits, prints or saves), when
    nothing in it can run a string. Source that does not parse is judged whole."""
    if len(text) > 200_000:
        return text
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                node.kind = None
                if len(node.value.split()) > 1:
                    node.value = ""
        out = ast.unparse(tree)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return text
    return text if _RUNS.search(out) else out


def _quote(field: str) -> str:
    """A field as shell text that parses back to itself; glob characters stay active."""
    return "'" + field.replace("'", "'\\''") + "'" if not _GLOB_CHARS.search(field) else \
        re.sub(rf"([^\w/.{_STAR}{_QM}{_LB}{_RB}{_UNK}-])", r"\\\1", field)


def _user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "")


_BUILTINS = {
    **dict.fromkeys(("echo", "printf", "print"), _Shell.do_echo),
    **dict.fromkeys(("pwd", "dirname", "basename", "realpath", "readlink", "grealpath",
                     "greadlink"), _Shell.do_text),
    **dict.fromkeys(("cd", "chdir", "pushd", "popd"), _Shell.do_cd),
    **dict.fromkeys(("eval", "trap", "watch", "hyperfine"), _Shell.do_eval),
    **dict.fromkeys(("source", "."), _Shell.do_source),
    **dict.fromkeys(("xargs", "gxargs", "parallel"), _Shell.do_xargs),
    **dict.fromkeys(("read", "mapfile", "readarray"), _Shell.do_read),
    **dict.fromkeys(("set", "shift", "unset", "shopt", "setopt"), _Shell.do_set),
    **dict.fromkeys(("alias", "hash"), _Shell.do_alias),
    **dict.fromkeys(("exit", "return", "break", "continue"), _Shell.do_leave),
    **dict.fromkeys(("find", "gfind"), _Shell.do_find),
    **dict.fromkeys(("fd", "fdfind"), _Shell.do_fd),
    **dict.fromkeys((*_LS, "du", "gdu", "tree", "locate", "plocate", "mdfind"),
                    _Shell.do_list),
    **dict.fromkeys(("docker", "podman", "kubectl", "nerdctl"), _Shell.do_container),
    "env": _Shell.do_env, "genv": _Shell.do_env, "su": _Shell.do_su, "ssh": _Shell.do_ssh,
    "mktemp": _Shell.do_mktemp, "tmux": _Shell.do_tmux, "screen": _Shell.do_tmux,
    **dict.fromkeys((":", "true"), lambda self, name, args, env, stdin: ""),
}


def tool_paths(text: str, cwd: str, budget: _Budget) -> list:
    """Real paths named by a path argument or pattern of a file tool."""
    sh = _Shell(cwd, budget)
    text = text.translate(_STRIP).replace("\0", "")
    if text[:1] == "~":
        text = _TL + text[1:]
    out = []
    for t in sh.tilde(text, sh.env):
        out += [p for p, _ in sh.resolve(t, sh.env)]
        if re.search(r"[*?\[{]", t):
            for b in _braces(t.translate(_ACTIVE), budget):
                out += [p for p, _ in sh.resolve(b, sh.env)]
    return [_fold(p) for p in dict.fromkeys(out)]


def shell_paths(command: str, cwd: str, budget: Optional[_Budget] = None) -> Iterable:
    """(folded real path, recursive) for everything a shell command would read."""
    budget = budget or _Budget()
    sh = _Shell(cwd, budget)
    sh.script(_Parser(command.replace("\0", "").translate(_STRIP), budget).script(), sh.env, None)
    # a persistent shell keeps a function for a later call: judge the body of one never called here
    names, k = list(sh.funcs), 0
    while k < len(names):
        if names[k] not in sh.called:
            env = sh.env.fork()
            env.dead = ""
            sh.command([names[k]], env, None)
            sh.called.add(names[k])
        k += 1
        if k == len(names):
            names = list(sh.funcs)    # judging a body may define more; earlier names keep their place
    return list(sh.paths)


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
    """Reason to refuse this tool call, or None. A call that cannot be judged is refused here: the
    adapters' fallback on an exception is only a name match, which a scan of / or ~ passes."""
    try:
        return _decide(tool_name, tool_input or {}, cwd, harness, transcript_path, now)
    except _Limit as exc:
        why = f"the command is too large to check ({exc}) — split it into smaller commands"
    except Exception as exc:  # noqa: BLE001 — fail closed, and say what broke
        why = (f"the session-store guard failed on this command ({type(exc).__name__}: "
               f"{str(exc)[:120]}) — rewrite it more simply and report the guard bug")
    _log({"decision": "refuse", "tool": tool_name, "harness": harness, "why": why[:200]})
    return why


def _decide(tool_name: str, tool_input: dict, cwd: str, harness: str, transcript_path: str,
            now: Optional[float]) -> Optional[str]:
    budget = _Budget()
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
        if re.search(r"session-grants\.json|session-access\.log", command) or any(
                re.search(r"\b(grant|revoke)\b", part[at:])
                for part in re.split(r"[\n;|&]", command)
                if (at := part.find("fleet-session-access")) >= 0):
            return "the grants file and the grant CLI are operator-only"
        cands.extend(shell_paths(command, cwd, budget))
        # Always run the fingerprint (a mixed command with one resolvable token must not skip
        # it); a match is accounted for when it is own/granted or a resolved path already judged it.
        resolved_comps, resolved_roots = set(), set()
        for p, _ in cands:
            budget.tick()
            for name, (r, _, per) in STORES.items():
                rr = _fold(_real(str(r)))
                if _under(p, rr):
                    resolved_roots.add(name)
                    if per:
                        resolved_comps.add(p[len(rr):].lstrip("/").split("/", 1)[0])
        for m in ([] if metadata_only(command, start=budget.start) else _FINGERPRINT.finditer(command)):  # backstop (r5)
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
                    cands.extend((p, False) for p in tool_paths(str(item), cwd, budget))
        scanning = tool_name in ("Grep", "Glob", "search_files")
        if scanning:
            has_path = bool(cands)
            if not has_path:
                cands = [(_fold(_real(cwd)), True)]
            for k in _PATTERN_KEYS:
                pat = tool_input.get(k)
                if pat and isinstance(pat, str) and pat.startswith(("/", "~")):
                    cands.extend((p, True) for p in tool_paths(pat, cwd, budget))
            cands = [(p, True) for p, _ in cands]
    for p, rec in cands:
        budget.tick()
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
