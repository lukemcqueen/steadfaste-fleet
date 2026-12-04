#!/usr/bin/env python3
"""tga_homes.py -- kit-home lookup shared by the fleet installer and the daemon.

Contract (slice 1a, P0.3 "Fleet token check" and P0.4 "env_file"):

CLI
    python3 -I tga_homes.py check-token [--user-home DIR]

    Reads ONE token from stdin; the token gets ONLY ``str.strip()`` (the
    caller already applied the env line rule).  Checks every kit home -- the
    default home ``<user home>/.telegram-agents`` first, then each line of the
    registry ``<user home>/.config/telegram-agents/homes`` in file order -- and
    prints one stdout line per finding, in that order, each distinct line once:

        MATCH <home>              a kit env holds the token
        CANNOT <path> <reason>    a path could not be checked

    Paths are printed with the user home abbreviated as ``~``; other paths are
    absolute.  Reasons: ``unreadable``, ``not searchable``,
    ``line N: not an absolute or ~/ path``, ``home lookup failed``,
    ``not a regular file``, ``timed out``.

    Return codes: 10 = some home matches; else 11 = some path could not be
    checked; else 0 (also the inert case: no default home and no registry).
    Any other rc (2 = usage error, 1 = crash) is the caller's case C6.

    ``<user home>`` is ``pwd.getpwuid(os.getuid()).pw_dir`` -- never ``$HOME``
    or ``$XDG_*``.  If that lookup fails the CLI prints ``CANNOT ~ home lookup
    failed`` and exits 11 (fail-closed).  ``--user-home DIR`` replaces the
    lookup for tests and prints ``TEST MODE: kit-token check uses DIR`` on
    stderr.

    ONLY the CLI entry point (``main``, run under ``__name__ == "__main__"``)
    arms ``signal.setitimer(signal.ITIMER_REAL, interval)`` (interval is a
    function argument defaulting to 10 s; never env or CLI) with a SIGALRM
    handler.  On expiry it prints ``CANNOT <path> timed out`` for the path it
    was reading (``~`` during the home lookup), leaves later paths unchecked
    and unreported, and exits 10 if a MATCH was already printed, else 11.
    Importing this module, ``check_token`` and ``lookup_kit_env_file`` never
    touch signals or timers.

Path rule (ancestors first)
    Paths under the user home are walked from ``~``, others from ``/``.  For
    each component: ``lstat`` then ``stat``.  The first component that does not
    resolve decides: ``lstat`` ENOENT -> ABSENT (nothing below can hold a
    token); ``lstat`` ok but ``stat`` ENOENT (dangling symlink) -> that
    component ``unreadable``; ``lstat`` ok but ``stat`` fails otherwise -> that
    component ``not searchable``; any other ``lstat`` error -> the PARENT
    ``not searchable``.  An env file or the registry must be a regular file
    after ``os.stat`` and again after ``os.fstat`` on a descriptor opened
    ``O_RDONLY|O_NONBLOCK`` (so it never blocks on a FIFO), else
    ``not a regular file``.  Undecodable UTF-8 counts as ``unreadable``.

In-process API (the daemon imports these lazily; no module-level side effects)
    parse_env(text) -> dict             the installer's env_values line rule
    TOKEN_KEY_RE                        kit bot-token key pattern
    default_user_home() -> str          raises HomeLookupError
    default_home(user_home) / registry_path(user_home) -> str
    walk(path, user_home) -> (status, path, reason, stat_result)
    check_token(token, user_home) -> (rc, lines)
    lookup_kit_env_file(env_file, user_home=None) -> dict
                                        raises KitConfigError with the exact
                                        ``kit config: env_file ...`` literal

Stdlib only, Python >= 3.9, NO imports from sibling modules: the file must run
as ``python3 -I tga_homes.py`` from any working directory.
"""
from __future__ import annotations

import errno
import os
import pwd
import re
import signal
import stat
import sys
from typing import Callable, Dict, List, Optional, Tuple

TOKEN_KEY_RE = re.compile(r"^TGA_(CLAUDE|CODEX|OPENCODE|PI|HERMES)_[0-9A-F]{12}_BOT_TOKEN$")

ABSENT = "absent"
OK = "ok"
PROBLEM = "problem"

R_UNREADABLE = "unreadable"
R_NOT_SEARCHABLE = "not searchable"
R_NOT_REGULAR = "not a regular file"
R_HOME_LOOKUP = "home lookup failed"
R_TIMED_OUT = "timed out"
R_NOT_KIT_HOME = "not in a known kit home"

DEFAULT_INTERVAL = 10


class HomeLookupError(Exception):
    """The uid's home directory could not be looked up (case C5)."""


class KitConfigError(Exception):
    """A kit env_file failed the daemon lookup; str() is the exact message."""


class _Timeout(BaseException):
    """Raised by the CLI's SIGALRM handler; BaseException so no OSError handler eats it."""


# --------------------------------------------------------------------------- parsing

def _split_lines(text: str) -> List[str]:
    # Same line splitting as iterating open(path, encoding="utf-8") (universal newlines).
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def parse_env(text: str) -> dict:
    """KEY=VALUE parse, byte-for-byte the installer's env_values rule."""
    vals = {}
    for line in _split_lines(text):
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


# --------------------------------------------------------------------------- homes

def default_user_home() -> str:
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception as e:  # KeyError, OSError, anything pwd raises
        raise HomeLookupError(str(e)) from e
    if not home:
        raise HomeLookupError("empty pw_dir")
    return home


def default_home(user_home: str) -> str:
    return os.path.join(user_home, ".telegram-agents")


def registry_path(user_home: str) -> str:
    return os.path.join(user_home, ".config", "telegram-agents", "homes")


def _parts(path: str) -> List[str]:
    return [p for p in path.split("/") if p not in ("", ".")]


def _split(path: str, user_home: str) -> Tuple[bool, List[str], List[str]]:
    """(under_home, home_parts, rest_parts) for an absolute-ised path."""
    if not path.startswith("/"):
        path = os.path.join(os.getcwd(), path)
    parts = _parts(path)
    uparts = _parts(user_home)
    if uparts and parts[:len(uparts)] == uparts:
        return True, uparts, parts[len(uparts):]
    return False, [], parts


def _display(path: str, user_home: str) -> str:
    under, _, rest = _split(path, user_home)
    if under:
        return "~/" + "/".join(rest) if rest else "~"
    return "/" + "/".join(rest)


def walk(path: str, user_home: str):
    """Ancestors-first walk.  Returns (status, raw_path, reason, stat_result).

    status OK      -> raw_path is the leaf, stat_result its os.stat()
    status ABSENT  -> raw_path is the first component whose lstat gave ENOENT
    status PROBLEM -> raw_path/reason name the component to report
    """
    under, uparts, rest = _split(path, user_home)
    base = "/" + "/".join(uparts) if under else "/"
    seq = [base]
    cur = base
    for comp in rest:
        cur = cur.rstrip("/") + "/" + comp
        seq.append(cur)
    parent = None
    st = None
    for comp in seq:
        try:
            os.lstat(comp)
        except OSError as e:
            if e.errno == errno.ENOENT:
                return ABSENT, comp, None, None
            return PROBLEM, parent if parent is not None else comp, R_NOT_SEARCHABLE, None
        try:
            st = os.stat(comp)
        except OSError as e:
            if e.errno == errno.ENOENT:
                return PROBLEM, comp, R_UNREADABLE, None
            return PROBLEM, comp, R_NOT_SEARCHABLE, None
        parent = comp
    return OK, seq[-1], None, st


def _read_fd(fd: int, path: str) -> bytes:
    """Read a descriptor to EOF (separate so tests can make a read block)."""
    chunks = []
    while True:
        b = os.read(fd, 65536)
        if not b:
            break
        chunks.append(b)
    return b"".join(chunks)


def _read_regular(path: str, st) -> Tuple[Optional[str], Optional[str]]:
    """(text, None) or (None, reason) for a leaf that walk() resolved."""
    if not stat.S_ISREG(st.st_mode):
        return None, R_NOT_REGULAR
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, R_UNREADABLE
    try:
        try:
            fst = os.fstat(fd)
        except OSError:
            return None, R_UNREADABLE
        if not stat.S_ISREG(fst.st_mode):
            return None, R_NOT_REGULAR
        try:
            data = _read_fd(fd, path)
        except OSError:
            return None, R_UNREADABLE
    finally:
        os.close(fd)
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, R_UNREADABLE


def _parse_registry(text: str, user_home: str):
    """Yield (line_no, home_or_None) for each non-blank, non-comment line."""
    for n, line in enumerate(_split_lines(text), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("~/"):
            yield n, os.path.join(user_home, line[2:])
        elif line.startswith("/"):
            yield n, line
        else:
            yield n, None


def _malformed(n: int) -> str:
    return "line %d: not an absolute or ~/ path" % n


def _env_of(home: str) -> str:
    return home.rstrip("/") + "/env" if home.rstrip("/") else "/env"


# --------------------------------------------------------------------------- token check

class _Checker:
    def __init__(self, token: str, user_home: str, emit: Callable[[str], None]):
        self.token = token.strip()
        self.uh = user_home
        self.emit = emit
        self.lines = []  # type: List[str]
        self.matched = False
        self.problem = False
        self.current = "~"

    def _out(self, line: str) -> None:
        if line in self.lines:
            return
        self.lines.append(line)
        self.emit(line)

    def cannot(self, raw: str, reason: str, display: bool = True) -> None:
        self.problem = True
        self._out("CANNOT %s %s" % (_display(raw, self.uh) if display else raw, reason))

    def check_home(self, home: str) -> None:
        env = _env_of(home)
        self.current = _display(env, self.uh)
        status, p, reason, st = walk(env, self.uh)
        if status == ABSENT:
            return
        if status == PROBLEM:
            self.cannot(p, reason)
            return
        text, reason = _read_regular(env, st)
        if reason:
            self.cannot(env, reason)
            return
        if not self.token:
            return
        for k, v in parse_env(text).items():
            if TOKEN_KEY_RE.match(k) and v == self.token:
                self.matched = True
                self._out("MATCH %s" % _display(home, self.uh))
                return

    def run(self) -> None:
        self.check_home(default_home(self.uh))
        reg = registry_path(self.uh)
        self.current = _display(reg, self.uh)
        status, p, reason, st = walk(reg, self.uh)
        if status == ABSENT:
            return
        if status == PROBLEM:
            self.cannot(p, reason)
            return
        text, reason = _read_regular(reg, st)
        if reason:
            self.cannot(reg, reason)
            return
        for n, home in _parse_registry(text, self.uh):
            if home is None:
                self.cannot(reg, _malformed(n))
            else:
                self.check_home(home)

    def rc(self) -> int:
        if self.matched:
            return 10
        return 11 if self.problem else 0


def check_token(token: str, user_home: str) -> Tuple[int, List[str]]:
    """Check one fleet token against every kit home.  No signals, no timers."""
    c = _Checker(token, user_home, lambda line: None)
    c.run()
    return c.rc(), list(c.lines)


# --------------------------------------------------------------------------- daemon lookup

def lookup_kit_env_file(env_file: str, user_home: Optional[str] = None) -> Dict[str, str]:
    """P0.4 ordered lookup; returns the parsed env mapping or raises KitConfigError.

    Never sets a signal handler or timer; opens only the registry (when needed)
    and env_file itself.
    """
    def reject(problem: str, reason: str) -> KitConfigError:
        return KitConfigError(
            "kit config: env_file %s cannot be verified: cannot verify against %s (%s)"
            % (env_file, problem, reason))

    if os.path.basename(env_file) != "env":
        raise KitConfigError("kit config: env_file %s must be named env" % env_file)
    if user_home is None:
        try:
            user_home = default_user_home()
        except HomeLookupError:
            raise reject("~", R_HOME_LOOKUP)
    uh = user_home
    env_dir = os.path.dirname(env_file) or "."
    # (1) bare, non-strict realpath (Python 3.9 has no strict= keyword).
    d = os.path.realpath(env_dir)
    # (2) default home: the registry is not read.
    member = d == os.path.realpath(default_home(uh))
    if not member:
        # (3) the registry; its own problems reject, ABSENT means no homes.
        reg = registry_path(uh)
        status, p, reason, st = walk(reg, uh)
        if status == PROBLEM:
            raise reject(_display(p, uh), reason)
        first_bad = None
        if status == OK:
            text, reason = _read_regular(reg, st)
            if reason:
                raise reject(_display(reg, uh), reason)
            for n, home in _parse_registry(text, uh):
                if home is None:
                    if first_bad is None:
                        first_bad = n
                    continue
                try:
                    if os.path.realpath(home) == d:
                        member = True
                        break
                except (OSError, ValueError):
                    continue  # an unrelated line cannot reject
        # (4) no line matched.
        if not member:
            if first_bad is not None:
                raise reject(_display(reg, uh), _malformed(first_bad))
            raise reject(_display(env_dir, uh), R_NOT_KIT_HOME)
    # (5) env_file itself, component by component.
    status, p, reason, st = walk(env_file, uh)
    if status == ABSENT:
        raise KitConfigError("kit config: env_file %s does not exist" % env_file)
    if status == PROBLEM:
        raise reject(_display(p, uh), reason)
    text, reason = _read_regular(env_file, st)
    if reason:
        raise reject(_display(env_file, uh), reason)
    return parse_env(text)


# --------------------------------------------------------------------------- CLI

_USAGE = "usage: tga_homes.py check-token [--user-home DIR]  (token on stdin)"


def main(argv: Optional[List[str]] = None, interval: float = DEFAULT_INTERVAL) -> int:
    """CLI entry point; the ONLY place that arms the SIGALRM self-timeout."""
    args = list(sys.argv[1:] if argv is None else argv)
    user_home = None
    if not args or args[0] != "check-token":
        print(_USAGE, file=sys.stderr)
        return 2
    rest = args[1:]
    if rest:
        if len(rest) == 2 and rest[0] == "--user-home" and rest[1]:
            user_home = rest[1]
        else:
            print(_USAGE, file=sys.stderr)
            return 2
    if user_home is not None:
        print("TEST MODE: kit-token check uses %s" % user_home, file=sys.stderr)
    token = sys.stdin.read().strip()

    def emit(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    checker = _Checker(token, user_home or "/", emit)

    def on_alarm(signum, frame):
        raise _Timeout()

    old_handler = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, interval)
    try:
        try:
            if user_home is None:
                checker.current = "~"
                try:
                    user_home = default_user_home()
                except HomeLookupError:
                    checker.cannot("~", R_HOME_LOOKUP, display=False)
                    return 11
                checker.uh = user_home
            checker.run()
            return checker.rc()
        except _Timeout:
            checker.cannot(checker.current, R_TIMED_OUT, display=False)
            return 10 if checker.matched else 11
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


if __name__ == "__main__":
    sys.exit(main())
