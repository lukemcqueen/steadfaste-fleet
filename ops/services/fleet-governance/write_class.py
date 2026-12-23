"""write_class.py — the host-neutral WRITE-CLASSIFICATION contract.

One implementation of "is this tool call a write?" for EVERY coding agent.
Extracted verbatim from the Hermes enforcer
(`plugins/governance-enforcer/__init__.py`), so a Hermes session and a pi/codex/
claude session classify a command identically — the "as well as the hermes
gateway" parity promise.

This module imports NOTHING harness-specific (stdlib only), so it can be
imported by the enforcer plugin, the loop-gov CLI, the loop-gov MCP server, and
any coding-agent adapter — one implementation, per-host ADAPTERS
(`docs/design/agent-interop.md`).

The extraction is proven lossless by `tests/test_write_class_parity.py`, which
asserts this module's verdicts equal a golden corpus captured from the current
enforcer.

Security invariants (carried over from the enforcer, still binding):
  * Interpreter `-c` forms (python3 -c, bash -c, node -e) are NEVER read-only —
    "no write intent" is not observable from the command string.
  * `doctor --fix` is not read-only (mutates the fleet).
  * sqlite3 CLI is not allowlisted (`.shell`, `-cmd`, load_extension execute).
  * Fail closed: a command is lock-free ONLY when it matches the strict
    read-only allowlist AND carries no composing metacharacter.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── Tool-name write classification ──────────────────────────────────────────
# MUST stay in lockstep with the enforcer's in-process set
# (plugins/governance-enforcer/__init__.py) — tests/test_write_class_parity.py
# asserts the two agree on a corpus, and asserts the ABSOLUTE verdict too.
# `memory` was removed from both on 2026-11-17: it writes a local MEMORY.md
# outside any git repo, so the lock was an impossible demand per write.

WRITE_TOOLS = {
    "write_file",
    "patch",
    "execute_code",
    "text_to_speech",
}

READ_TOOLS = {
    "read_file",
    "search_files",
    "session_search",
    "web_search",
    "web_extract",
    "vision_analyze",
    "skill_view",
    "skills_list",
    "tool_search",
    "tool_describe",
}

CONDITIONAL_WRITE_TOOLS = {
    "terminal",
    "cronjob",
    "skill_manage",
    "process",
    "computer_use",
}

WRITE_CRON_ACTIONS = {"create", "update", "remove"}
WRITE_SKILL_ACTIONS = {"create", "edit", "delete", "write_file", "remove_file", "patch"}
WRITE_PROCESS_ACTIONS = {"write", "submit", "close", "kill"}
WRITE_COMPUTER_USE_ACTIONS = {
    "click", "double_click", "right_click", "middle_click",
    "drag", "scroll", "type", "key", "set_value", "focus_app",
}

# Terminal commands that modify state — require governance lock.
WRITE_COMMAND_PATTERNS = [
    r"\s*(sudo\s+)?(rm|mv|cp|install|apt|apt-get|dpkg|brew|make|cmake|docker compose|kubectl)\s",
    r"\s*(sudo\s+)?(systemctl|service)\s+(start|stop|restart|reload|enable|disable|daemon-reload)\s",
    r"\s*(sudo\s+)?(chmod|chown|chattr|mkfs|fdisk|mount|umount|dd)\s",
    r"\s*(sudo\s+)?(sed|awk|tee)\s.*-i\s",
    r"\s*(sudo\s+)?(git)\s+(push|commit|merge|rebase|reset|cherry-pick|branch\s+-[dD]|tag|stash|checkout|restore|clean|rm|mv|update-ref|config|submodule)\s",
    r"\s*(sudo\s+)?(cronjob)\s+(create|update|remove|delete)",
    r"\s*(sudo\s+)?(uv|python3?)\s.*-(m\s+pip\s+install)",
    # guard: (python|python3)\s.*-c
    r"\s*(sudo\s+)?python3?\s+-c\s",
    # guard: (bash|sh|zsh)\s+-c
    r"\s*(sudo\s+)?bash\s+-c\s",
    r"\s*(sudo\s+)?wget\s.*-O\s",
    r"\s*(sudo\s+)?curl\s.*-o\s",
    r"\s*(sudo\s+)?nohup\s",
    r"\s*(sudo\s+)?docker\s+(run|build|push|commit|tag|save|load|rmi|system\s+prune)",
    r"\s*(sudo\s+)?crontab\s",
    r"\s*(sudo\s+)?(usermod|groupmod|useradd|groupadd|passwd)\s",
    r"\s*(sudo\s+)?ufw\s+(enable|disable|allow|deny|reject|delete|reset)",
    r"\s*(sudo\s+)?nginx\s+(-s\s+(reload|stop|quit))",
    r"\s*(sudo\s+)?journalctl\s+--rotate",
    r"\s*(sudo\s+)?(printf|cat|tee|head|tail|grep|find)\s+.*>\s",
    r"\s*(sudo\s+)?(printf|cat)\s+.*<<\s",
    r"\s*(sudo\s+)?(touch|mkdir|ln|rsync|unzip|tar|mkfifo|tee)\s",
    r"\s*(sudo\s+)?(npx|yarn|go|cargo|flatpak|snap)\s",
    r"\s*(sudo\s+)?(pip3?|npm)\s+(install|uninstall|remove|update|upgrade)",
    r"\s*echo\s+.*>\s",
    # guard: interpreter + script file execution
    r"\s*(sudo\s+)?(python3(?:\.\d+)?|node|ruby|perl|bash|sh|zsh)\s+[^\s-][^\s]*\.(py|js|rb|pl|sh)(?:\s|$)",
]


def is_terminal_write(args: Dict[str, Any]) -> bool:
    """True when a terminal tool call's command string is a write/modify op."""
    command = args.get("command", "")
    if not command:
        return False
    for pattern in WRITE_COMMAND_PATTERNS:
        if re.search(pattern, command):
            return True
    return False


# Read-only terminal commands that NEVER need a governance lock.
READONLY_COMMAND_PATTERNS = [
    r"^\s*(ls|cat|head|tail|less|more|grep|find|which|whoami|id|pwd|date|stat|file|du|wc|sort|uniq|diff|comm|env|printenv|getent|nproc|lscpu|lsblk|pgrep)(?:\s|$)",
    r"^\s*(ps|top|htop|df|free|uptime|uname|hostname|dmesg|journalctl|ss|netstat)(?:\s|$)",
    r"^\s*(cd|echo|printf|true|false)(?:\s|$)",
    r"^\s*(?:test|\[)(?:\s|$)",
    r"^\s*command\s+-[vV](?:\s|$)",
    # `ls-remote` is a NETWORK READ (queries refs on the remote; no local ref,
    # index or file changes) — the same class as an allowlisted `curl` GET, and
    # the only way to answer "is my checkout current vs the live remote?" without
    # opening a governance cycle. `fetch` is deliberately NOT here: it writes
    # FETCH_HEAD and remote-tracking refs, so it stays write-class.
    # `blame`/`shortlog`/`whatchanged`/`grep` are pure reads and were wrongly
    # refused (the Pi adapter already allowed them, so the two tables also
    # DISAGREED about them). `reflog` reads bare, so it is allowlisted here and
    # its mutating verbs are rejected by a guard below.
    r"^\s*(git)\s+(?:-C\s+\S+\s+|--no-pager\s+|--no-optional-locks\s+)*(status|log|diff|show|branch|stash\s+list|rev-parse|rev-list|for-each-ref|ls-files|ls-tree|cat-file|show-ref|merge-base|describe|ls-remote|blame|shortlog|whatchanged|grep|reflog)",
    r"^\s*(docker)\s+(ps|images|logs|inspect|stats|top|port|events|version|info|diff|history)",
    r"^\s*(docker\s+compose)\s+(ps|logs|config|top|images|events|port)",
    r"^\s*(pip|npm)\s+(list|show|search)",
    r"^\s*(hermes)\s+(--version|doctor|config\s+get|config\s+show|config\s+path|config\s+check|env-path)",
    r"^\s*(systemctl)\s+(is-active|is-enabled|is-failed|status|show|list-units|list-timers|list-sockets|list-services|list-jobs|list-dependencies|get-default|show-environment|cat)",
    r"^\s*(systemctl)\s+list-unit-files\b",
    # curl is a READ unless a flag makes it upload, write a file or load a
    # config — every such flag is refused by _READONLY_MUTATION_GUARDS (single
    # flags AND short-flag clusters like -so / -sSO). 2026-12-03: the old
    # shape-specific patterns refused `curl -s --max-time 3 URL`.
    r"^\s*curl\s+",
    r"^\s*(hermes)\s+mcp\s+(list|test)\b",
    r"^\s*(mycortex)\s+(list|search|stats|doctor)\b",
    r"^\s*(mycortex)\s+sources\s+list\b",
    r"^\s*(mycortex)\s+answer\s+(search|stats)\b",
    # 2026-12-03 friction review: pure text/inspection tools agents pipe into
    # (`printenv X | cut`, `cat f | jq`) that were refused for want of a row.
    # None can write a file or run a command (tree -o is guarded below; xxd is
    # deliberately absent — `xxd in out` writes `out`).
    r"^\s*(cut|tr|jq|column|nl|rev|tac|basename|dirname|realpath|readlink|cmp|seq|type|tree|lsof|od|hexdump|strings|md5|md5sum|shasum|sha1sum|sha256sum|cksum|sw_vers|vm_stat)(?:\s|$)",
    r"^\s*memory_pressure(?:\s+-Q)?\s*$",  # -l/-S SIMULATE pressure
    r"^\s*launchctl\s+(list|print)(?:\s|$)",
    r"^\s*defaults\s+read(?:\s|$)",
    r"^\s*plutil\s+-p(?:\s|$)",
    r"^\s*(hermes)\s+cron\s+(list|show|status)\b",
    r"^\s*(hermes)\s+cron\s+notepad\s+\S+\s+(list|get|show)\b",
    r"^\s*(hermes)\s+memory\s+status\b",
    # awk prints; its escape hatches (system(), -f program files, gawk's
    # -i inplace / -l extensions) are guarded below, and `print > file` /
    # `"cmd" | getline` already fail on the redirect / segment checks.
    r"^\s*awk(?:\s|$)",
    # sed ONLY in its line-print form: `sed -n '<N>[,<M>|,$]p' file`. Any other
    # script (s///, w, e, -i) stays write-class — sed scripts can write/execute.
    # (Matched AFTER quote neutralization, which drops `$` inside quotes — so
    # `sed -n '$p'` arrives as `sed -n p`.) Extra scripts/in-place flags are
    # refused by _READONLY_MUTATION_GUARDS.
    r"^\s*sed\s+-n\s+(?:\d+|\$)?(?:,(?:\d+|\$)?)?p(?:\s|$)",
]

# Harmless redirections — discarded output or an fd duplicate. Removed BEFORE
# the metacharacter check so `cmd 2>/dev/null` / `cmd 2>&1` / `&>/dev/null`
# classify by `cmd` alone (2026-12-03: 720 of 2,001 lock refusals in 60 days of
# Hermes history were read-only commands carrying one of these). The target must
# be exactly /dev/null, bounded by whitespace / a separator / end, so
# `>/dev/null2` and `>/dev/null/../x` are untouched and still refuse.
_HARMLESS_REDIRECT = re.compile(
    r"(?:(?<=\s)|^)(?:[012]?>>?|&>>?)\s*/dev/null(?=$|[\s;|&)])"
    r"|(?:(?<=\s)|^)[012]?>&[012](?=$|[\s;|&)])"
    r"|(?:(?<=\s))(?:-o|--output)\s+/dev/null(?=$|[\s;|&)])"
)

# A plain input redirect — `cmd < file` — only READS `file` (2026-12-23 governance
# review S5: `wc -l < f` needed a lock). Qualifies ONLY as `<`, optional space, then
# a path of plain characters, bounded by whitespace / a separator / end. Anything
# else keeps the `<` and so still refuses: `<<` heredoc, `<<<` here-string, `<>`
# (opens read-write and creates the file), `<&` fd dup, `<(...)` process
# substitution, a `$`/backtick/quote-built path, an fd-numbered `3<`, and
# `< f<g`. The segment must still start with an allowlisted command, so
# `bash < script.sh` / `xargs rm < list` stay write-class.
_HARMLESS_INPUT_REDIRECT = re.compile(
    r"(?:(?<=\s)|^)<\s*(?![-<>&(])[\w./~+@%:,=-]+(?=$|[\s;|&)])"
)

# A `$(...)` whose inner text is itself a read-only command (no nesting, no
# backtick, no redirect) is replaced by a placeholder; the segment holding it
# must then start with a command whose ARGUMENTS cannot turn it into a write
# (`find . $(echo -delete)` must still refuse, so find is not in this set).
_READONLY_SUBST = re.compile(r"\$\(([^()`$<>]*)\)")
_SUBST_PLACEHOLDER = "__READONLY_SUBST__"
_SUBST_SAFE_HEADS = {
    "echo", "printf", "cd", "ls", "cat", "head", "tail", "wc", "stat", "file",
    "du", "grep", "basename", "dirname", "readlink", "realpath", "which", "test", "[",
}

_COMMAND_FORBIDDEN_METACHARS = re.compile(r"[<>`]|\$\(|\|\||\n|(?<!&)&(?!&)")
_COMMAND_SEPARATORS = re.compile(r"&&|;|\|")
# `||` between segments is no riskier than `&&`: every segment is still checked
# on its own (2026-12-03 — `ls x || echo none` was refused).
_READONLY_FORBIDDEN_METACHARS = re.compile(r"[<>`]|\$\(|\n|(?<![&|])&(?![&>])")
_READONLY_SEPARATORS = re.compile(r"\|\||&&|;|\|")

_READONLY_MUTATION_GUARDS = [
    re.compile(r"\bfind\b[^|;]*\s-(exec|execdir|ok|okdir|delete|fprint|fprintf|fls)\b"),
    re.compile(r"\bsort\b[^|;]*(\s-o\s|\s--output[=\s])"),
    re.compile(r"\bdate\b[^|;]*\s(-s|--set)\b"),
    re.compile(r"\bhostname\s+[^-\s]"),
    re.compile(r"\bdmesg\b[^|;]*\s(-C|-c|--clear)\b"),
    re.compile(r"\bjournalctl\b[^|;]*--(vacuum-\w+|rotate|flush|sync|relinquish-var)"),
    re.compile(
        r"\bcurl\b[^|;]*\s(-d|--data[\w-]*|-X|--request|-F|--form|-T|--upload-file"
        r"|-o|--output|-O|-J|--remote-name|-c|--cookie-jar)\b"
    ),
    re.compile(r"\bgit\b[^|;]*\s(--output|-o\s)"),
    re.compile(r"\b(cat|head|tail|grep|wc|diff|comm|uniq|stat)\b[^|;]*\s--output[=\s]"),
    re.compile(r"\bgit\s+branch\b[^|;]*(?:\s+(?!-)\S)"),
    # `git reflog` reads (allowlisted above), but `expire`/`delete` REWRITE reflog
    # entries — they can orphan commits, so those verbs stay write-class.
    re.compile(r"\bgit\b[^|;]*\breflog\b[^|;]*\b(expire|delete)\b"),
    re.compile(r"\benv\b[^|;&]*(?:\s+(?:-{1,2}[\w-]+|\w+=\S*))*\s+(?![- \w]+=)(?!-)[^|;&\s]"),
    # curl: config files can carry any option; -D/--trace*/--libcurl/--stderr/
    # --etag-save/--hsts/--alt-svc write files; --json uploads. A short-flag
    # CLUSTER (-so, -sSO, -sd) is checked letter by letter.
    re.compile(
        r"\bcurl\b[^|;]*\s(-K|--config|-D|--dump-header|--trace[\w-]*|--libcurl"
        r"|--stderr|--etag-save|--hsts|--alt-svc|--json|--remote-name-all)\b"
    ),
    re.compile(r"\bcurl\b[^|;]*\s-[a-zA-Z]*[oOdFTKDcXJ][a-zA-Z]*(?=\s|$)"),
    re.compile(r"\bawk\b[^|;]*(system\s*\(|\s-(f|i|l|E)\b|--(file|include|load|exec|source)\b)"),
    re.compile(r"\btree\b[^|;]*\s-[a-zA-Z]*o"),
    re.compile(r"\bsed\b[^|;]*\s(-[a-zA-Z]*[ief][a-zA-Z]*|--in-place[=\w]*|--expression|--file)(?=\s|$|=)"),
]


# Quote handling (2026-12-03). Text inside single quotes is literal to the
# shell; inside double quotes only `$`, backtick and backslash stay special. So
# before the syntax checks, metacharacters INSIDE quotes are dropped and the
# quote characters themselves removed: `grep -E 'a|b'` is one segment, and
# `find . '-delete'` exposes `-delete` to the mutation guards (it used to hide
# behind the quote and classify read-only). An unterminated quote refuses.
_SQ_DROP = set("<>`$|;&()")
_DQ_DROP = set("<>|;&")


def _neutralize_quotes(command: str):
    out = []
    i, n, state = 0, len(command), None
    while i < n:
        ch = command[i]
        if state is None:
            if ch == "\\" and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
                continue
            if ch == "'":
                state = "s"
            elif ch == '"':
                state = "d"
            else:
                out.append(ch)
        elif state == "s":
            if ch == "'":
                state = None
            elif ch not in _SQ_DROP:
                out.append(ch)
        else:
            if ch == "\\" and i + 1 < n:
                nxt = command[i + 1]
                if nxt not in _DQ_DROP:
                    out.append(nxt)
                i += 2
                continue
            if ch == '"':
                state = None
            elif ch not in _DQ_DROP:
                out.append(ch)
        i += 1
    return None if state else "".join(out)


# awk's quoted PROGRAM is its own language: `print > "f"` writes, `print | "sh"`
# and `"cmd" | getline` execute, system() executes. Checked on the ORIGINAL text,
# because quote neutralization would otherwise hide exactly these.
_AWK_PROGRAM = re.compile(r"\bawk\b[^'\"|;&]*(['\"])(.*?)\1", re.S)
_AWK_PROGRAM_WRITE = re.compile(r"[>|]|\bsystem\s*\(|\bgetline\b")


def _awk_program_writes(command: str) -> bool:
    return any(_AWK_PROGRAM_WRITE.search(m.group(2)) for m in _AWK_PROGRAM.finditer(command))


def _strip_readonly_substitutions(command: str):
    """Replace each read-only `$(...)` with a placeholder.

    Returns the rewritten command, or None when a substitution is NOT read-only
    (the caller then refuses). Anything the narrow pattern cannot parse — a
    nested `$(`, a backtick, a paren inside — is left in place and the
    forbidden-metacharacter check refuses it (fail closed).
    """
    while True:
        m = _READONLY_SUBST.search(command)
        if not m:
            return command
        inner = m.group(1).strip()
        if not inner or not is_readonly_command(inner):
            return None
        command = command[:m.start()] + _SUBST_PLACEHOLDER + command[m.end():]


def is_readonly_command(command: str) -> bool:
    """Fail-closed read-only terminal check (compound-aware).

    Lock-free ONLY when, after discarding harmless redirections (to /dev/null,
    fd dups) and read-only `$(...)` substitutions: no forbidden metacharacter
    (>, <, `, $(), lone &, newline) remains; every `|`/`||`/`&&`/`;` segment
    independently matches the strict read-only allowlist; no mutating flag rides
    inside an allowlisted primitive; and a segment holding a substitution starts
    with a command whose arguments cannot make it write.
    """
    if not command:
        return False
    if re.search(r"hermes\s+doctor", command) and re.search(r"--fix|-f\b", command):
        return False
    if "\n" in command:
        return False
    if _awk_program_writes(command):
        return False
    neutral = _neutralize_quotes(command)
    if neutral is None:
        return False
    command = _HARMLESS_REDIRECT.sub(" ", neutral)
    command = _HARMLESS_INPUT_REDIRECT.sub(" ", command)
    stripped = _strip_readonly_substitutions(command)
    if stripped is None:
        return False
    command = stripped
    if _READONLY_FORBIDDEN_METACHARS.search(command):
        return False
    for guard in _READONLY_MUTATION_GUARDS:
        if guard.search(command):
            return False
    segments = [s.strip() for s in _READONLY_SEPARATORS.split(command)]
    if not segments or any(not s for s in segments):
        return False
    for segment in segments:
        if not any(re.search(pattern, segment) for pattern in READONLY_COMMAND_PATTERNS):
            return False
        if _SUBST_PLACEHOLDER in segment:
            head = segment.split()[0]
            if head not in _SUBST_SAFE_HEADS:
                return False
    return True


# ── Sanctioned lock-free recovery command ────────────────────────────────────
# (2026-11-12: the pre-migration repo name `hermes-cortex` was REMOVED from the
# accept list — the migration is complete.)
_SANCTIONED_FLEET_UPDATE_RE = re.compile(
    r"^\s*(?:bash\s+)?(?:~|" + re.escape(str(Path.home())) + r")/steadfaste-fleet/ops/scripts/(?:fleet-update)\.sh"
    r"(?:\s+(?:--dry-run|--status|--delta|--clean-stale))*\s*$"
)


def is_sanctioned_fleet_update_command(command: str) -> bool:
    if not command:
        return False
    if _COMMAND_FORBIDDEN_METACHARS.search(command) or _COMMAND_SEPARATORS.search(command):
        return False
    return _SANCTIONED_FLEET_UPDATE_RE.fullmatch(command) is not None


# ── /tmp cleanup is sanctioned and lock-free ─────────────────────────────────
_TMP_SCRATCH_ROOTS = ("/tmp",)


def _resolve_scratch_roots() -> list:
    roots = []
    for r in _TMP_SCRATCH_ROOTS:
        try:
            roots.append(os.path.realpath(r))
        except (OSError, RuntimeError):
            continue
    return roots


def _operand_under_scratch(operand: str) -> bool:
    if not operand or not operand.startswith(("/", "$")):
        return False
    if any(ch in operand for ch in ("*", "?", "[", "{", "}", "~")):
        return False
    if operand.startswith("$"):
        operand = os.path.expandvars(operand)
        if not operand or not operand.startswith("/"):
            return False
    if "/.." in operand or operand.startswith("..") or operand.endswith("/.."):
        return False
    try:
        resolved = os.path.realpath(operand)
    except (OSError, RuntimeError):
        return False
    if resolved in _resolve_scratch_roots():
        return False
    for root in _resolve_scratch_roots():
        if resolved.startswith(root + "/"):
            return True
    return False


def is_sanctioned_tmp_cleanup_command(command: str) -> bool:
    if not command:
        return False
    if re.search(r"[<>`\[\]{}]|\$\(|\$\{|\|(?!\|)|(?:^|[^&]);(?:[^&]|$)|\n"
                 r"|\bsudo\b|\bmv\b|\bcd\b|\*\??|\?\??", command):
        return False
    if re.search(r"&&\s*[|;]|&&\s*$|^\s*&&", command):
        return False
    segments = _COMMAND_SEPARATORS.split(command)
    segments = [s.strip() for s in segments if s.strip()]
    if not segments:
        return False
    for i, seg in enumerate(segments):
        toks = seg.split()
        head = toks[0] if toks else ""
        if head in ("echo", "printf"):
            if i != len(segments) - 1:
                return False
            if len(toks) != 2 or toks[1].startswith(("-", "/", "$", "~")):
                return False
            continue
        if head not in ("rm", "rmdir", "/bin/rm", "/usr/bin/rm"):
            return False
        for tok in toks[1:]:
            if tok.startswith("-") and tok in ("-f", "-r", "-rf", "-fr", "-d"):
                continue
            if not _operand_under_scratch(tok):
                return False
    # A cleanup must remove something: a lone `echo X` is a read, not a
    # sanctioned tmp cleanup (it was labelled one — 2026-12-03).
    return any(s.split()[0] in ("rm", "rmdir", "/bin/rm", "/usr/bin/rm") for s in segments)


# ── Plan-review record is sanctioned and lock-free ───────────────────────────
_PLAN_REVIEW_SCRIPT_NAMES = ("adversarial-review.py",)


def _plan_review_material_ok(command: str) -> bool:
    return bool(re.search(r"--material-file\s+\S+", command)) or bool(
        re.search(r"--material\s+\S+", command))


def is_sanctioned_plan_review_command(command: str) -> bool:
    if not command:
        return False
    if _COMMAND_FORBIDDEN_METACHARS.search(command) or _COMMAND_SEPARATORS.search(command):
        return False
    if re.search(r"\bsudo\b", command):
        return False
    if re.search(r"\b--sweep\b", command):
        return False
    if not re.search(r"\bpython3?\b", command):
        return False
    if not any(name in command for name in _PLAN_REVIEW_SCRIPT_NAMES):
        return False
    if not re.search(r"--cycle-id\s+\d+", command):
        return False
    if not re.search(r"--reviewer-id\s+\S+", command):
        return False
    if not _plan_review_material_ok(command):
        return False
    if not re.search(r"(?<![\w-])--re-review\b", command) and not re.search(
            r"(?<![\w-])--review\b", command):
        return False
    return True


# ── Loop-governance DB is append-only: raw mutation BLOCKED ──────────────────
_GOV_DB_BASENAME = "loop-governance.db"
_GOV_DB_MUTATE_VERBS = re.compile(
    r"(?:DELETE\s+FROM|DROP\s+TABLE|DROP\s+INDEX|UPDATE\s+\w+|"
    r"ALTER\s+TABLE|CREATE\s+TABLE|INSERT\s+INTO|REPLACE\s+INTO|"
    r"VACUUM|REINDEX)", re.IGNORECASE)
_RECORD_REVIEW_NAMES = ("record-review.py",)


def _mentions_governance_db(command: str) -> bool:
    return _GOV_DB_BASENAME in command


def _has_db_path_arg(command: str) -> bool:
    return bool(re.search(r"--db(?:\s+|=)\S*", command))


def _is_sanctioned_gov_db_writer(command: str) -> bool:
    if re.search(r"\bpython3?\b", command) and re.search(
            r"adversarial-review\.py", command):
        return True
    if re.search(r"\bpython3?\b", command) and any(
            n in command for n in _RECORD_REVIEW_NAMES):
        return True
    return False


def is_governance_db_mutation_command(command: str) -> bool:
    """True when a write-class command mutates the governance DB outside the
    sanctioned writers. Fail open for reads — targets MUTATION only."""
    if not command or not _mentions_governance_db(command):
        return False
    if _is_sanctioned_gov_db_writer(command):
        return False
    if re.search(r"\bsqlite3\b", command) and _GOV_DB_MUTATE_VERBS.search(command):
        return True
    if re.search(r"\bpython3?\b", command) and _GOV_DB_MUTATE_VERBS.search(command):
        return True
    if re.search(r"\bpython3?\b", command) and _has_db_path_arg(command):
        return True
    return False


# ── Tool-name dispatch ───────────────────────────────────────────────────────

def is_cronjob_write(args: Dict[str, Any]) -> bool:
    return args.get("action", "") in WRITE_CRON_ACTIONS


def is_skill_write(args: Dict[str, Any]) -> bool:
    return args.get("action", "") in WRITE_SKILL_ACTIONS


def is_process_write(args: Dict[str, Any]) -> bool:
    return args.get("action", "") in WRITE_PROCESS_ACTIONS


def is_computer_use_write(args: Dict[str, Any]) -> bool:
    return args.get("action", "") in WRITE_COMPUTER_USE_ACTIONS


def is_write_tool(tool_name: str, args: Dict[str, Any]) -> bool:
    if tool_name in WRITE_TOOLS:
        return True
    if tool_name == "terminal":
        command = args.get("command", "")
        return not is_readonly_command(command)
    if tool_name == "cronjob" and is_cronjob_write(args):
        return True
    if tool_name == "skill_manage" and is_skill_write(args):
        return True
    if tool_name == "process" and is_process_write(args):
        return True
    if tool_name == "computer_use" and is_computer_use_write(args):
        return True
    return False

# ── PII content gate predicate ───────────────────────────────────────────────
# Real email addresses in the SHARED surface (~/.hermes/skills and
# ~/steadfaste-fleet — the public repo) block the write. This closes the
# gap where skill_manage writes never pass a git commit (so the
# pre-commit secret-leak-detector never ran) — see the 2026-08-04
# Titus PII incident. Writes OUTSIDE the shared surface (client
# projects, /tmp, other repos) are never blocked — the git hook still
# warns at commit time. Placeholder domains are allowlisted.
# NOTE: keep PLACEHOLDER_DOMAIN_RE in sync with
# ops/scripts/secret-leak-detector.sh (PLACEHOLDER_DOMAIN_RE).
_PII_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z][A-Za-z0-9.-]*\.[A-Za-z]{2,}"
)
_PLACEHOLDER_DOMAIN_RE = re.compile(
    r"^(|\.*)(example\.(com|org|net)|client-domain\.com|customer\.org|"
    r"contoso\.com|test\.com|email\.com|b\.com|ex\.com|github\.com|"
    r"gitlab\.com|pinggy\.io|localhost\.run|openssh\.com|libssh\.org|"
    r"cluster\.mongodb\.net|all-hands\.dev|agentmail\.to|domain\.tld|"
    r"test|local|internal|acme)$"
)

# ── PII guard extensions (Luke 2026-08-24) ─────────────────────────────────
# Personal identifiers that must NEVER enter the public repo / shared skills,
# even inside otherwise-innocent prose. Each is UNIQUELY personal — NOT a
# functional username. Bare first names (luke/amy) stay allowed because
# they're functional bus-routing usernames in this codebase.
#
# Stored as digests, not literals. This file is public, and a readable
# deny-list is itself an index of the identifiers it protects: it tells every
# reader exactly which strings to search for. The gate hashes candidate
# substrings of the content and matches them against these digests, so it
# still detects a term it never spells out. Each entry is the base64 of the
# raw SHA-256, which is shorter than hex and — unlike a hex digest — cannot
# contain a seven-digit run that this module's own phone pattern would flag.
# The `# length N` comment is the entry's length; it bounds the scan.
#
# To add or verify an entry — and to see which values these digests stand for
# — see docs/design/pii-denylist-digests.md.
_PII_SENSITIVE_DIGESTS = frozenset(
    base64.b64decode(v) for v in (
        "d8AerFldUky+80Uybr+srJdRML6hy4Cfqn8pWYJKisY=",  # length 7
        "39FK/mZ2ftxwx3jPIwib6pGRDJGtG7qyGfqdtWUYY+s=",  # length 17
        "t7hTWY/MlZWpd+JLj6Ej4WTVL0ZjQwfG/m/HuIGT03k=",  # length 10
        "28twIUXEvu0Zy+fIr8K3WuPHafp2tosxuo9V1t7/9Hk=",  # length 11
        # The operator's WAN address, seen inside the deployed nginx allow-list.
        # Unlike a bare first name (a functional bus-routing username here) this
        # value is uniquely personal, so it is the one that belongs under hashed
        # control. HOISTED VERBATIM from the pre-RS1 enforcer deny-list
        # (parity, not a new entry — see test_pii_digest_set_matches_the_pre_hoist_enforcer):
        # a write carrying it is REFUSED, rather than merely warned about by
        # the pre-commit detector.
        "h+71hTGfB1rKnFei8vZJo7SWiNWtgdWR6CKwKupPw6o=",  # length 13
    )
)
_PII_SENSITIVE_LENGTHS = (7, 10, 11, 13, 17)

# The surname entry. It is allowed ONLY as the owner segment of the repo's own
# public URL — the README and docs must be able to link that URL even though
# the owner segment embeds the surname. No other entry is ever allowed.
_PII_SENSITIVE_URL_ALLOWED = frozenset({
    base64.b64decode("d8AerFldUky+80Uybr+srJdRML6hy4Cfqn8pWYJKisY=")
})
_PII_SENSITIVE_OK_RE = re.compile(r"fleet-operator(/|$)", re.IGNORECASE)
# The repo's OWN public GitHub URL, with the owner segment left GENERIC so the
# handle is not restated here. Covers https (github.com / raw.githubusercontent
# .com / shields.io badge) and the git@ ssh form.
# Both repo names are sanctioned: the current canonical name AND the renamed
# name (steadfaste-fleet, 2026-11-03 operator-approved migration), because the
# legacy URL redirects forever and already-published docs/tests reference it.
# STALE-path literal: the pre-migration repo name `hermes-cortex` is kept HERE
# on purpose. The old repo URL redirects forever on GitHub, and already-published
# docs/tests reference it — the gate must keep recognizing the fleet's OWN
# legacy URL as a known repo URL, or it would flag it as a leak (e.g. the
# LEGACY literal in fleet-set-origin.sh trips on every commit). All other
# active hermes-cortex tokens were removed 2026-11-12; this one is detection.
_PII_REPO_URL_RE = re.compile(
    r"(?:https?://(?:github\.com|raw\.githubusercontent\.com|"
    r"img\.shields\.io/github/license)/|git@github\.com:)"
    r"[A-Za-z0-9._-]+/(?:hermes-cortex|steadfaste-fleet)(?:\.git)?(?=/|$|\s|[),.;])",
    re.IGNORECASE,
)


def _pii_sensitive_hits(content: str):
    """Yield (start, end, digest) for every deny-listed identifier in content.

    Matching is by SHA-256 of the candidate substring, so this module never
    holds the identifiers themselves — only their digests. Candidate windows
    are every substring of a deny-listed length, so a term embedded inside a
    longer token (a URL owner segment, say) is still found.
    """
    low = content.lower()
    n = len(low)
    for length in _PII_SENSITIVE_LENGTHS:
        if length > n:
            continue
        for i in range(n - length + 1):
            if not low[i].isalnum():
                continue
            digest = hashlib.sha256(low[i:i + length].encode("utf-8")).digest()
            if digest in _PII_SENSITIVE_DIGESTS:
                yield i, i + length, digest


# Phone numbers. The trigger is deliberately NARROW: it matches a number that is
# phone-SHAPED, never a bare run of digits that another format also produces.
_PII_PHONE_RE = re.compile(
    r"(?<![\d+])"
    r"(?:"
    r"\+\d{8,15}"                                              # E.164
    r"|\+\d{1,3}[-\s]\(?\d{1,4}\)?[-\s]\d{3,4}[-\s]?\d{3,4}"   # +CC then grouped
    r"|\(?\d{2,4}\)?[-\s]\d{3,4}[-\s]\d{4}"                    # two-separator national
    r")"
    r"(?!\d)"
)

# Canonical UUIDs are IDENTIFIERS, not phone numbers, and they are removed
# before the phone scan.
_PII_UUID_RE = re.compile(
    r"(?<![0-9a-fA-F])"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"(?![0-9a-fA-F])"
)

# Private server URLs — a URL whose host is NOT a well-known public site is
# flagged as personal-infra exposure. Well-known public hosts pass.
_PII_SERVER_URL_RE = re.compile(r"https?://([a-z0-9.-]+)", re.IGNORECASE)
# Hardcoded absolute home paths (Linux /home/<user>/, macOS /Users/<user>/,
# root's /root/). These are machine-specific and expose the operator account;
# the shared surface must use ~ / $HOME / Path.home() (2026-11-04 home-folder
# gate hardening).
_HOME_ABS_RE = re.compile(
    r"/(?:home/[a-zA-Z][a-zA-Z0-9_-]*(?=/)|Users/[a-zA-Z][a-zA-Z0-9_-]*(?=/)|root(?=/))",
    re.IGNORECASE,
)
_PUBLIC_HOST_RE = re.compile(
    r"^(github\.com|gitlab\.com|docs\.[a-z0-9.-]+|localhost|127\.0\.0\.1|"
    r"[a-z0-9.-]+\.(org|io|dev|"
    r"com|net|ai|co|app|edu)(/|$))"
    r"|^(api\.|www\.|openai\.com|anthropic\.com|himalayas\.app|"
    r"crossover\.com|ziprecruiter\.com|remoterocketship\.com|"
    r"dynamitejobs\.com|jobicy\.com|seoulstart\.com|dev-korea\.com|"
    r"kowork\.kr|weworkremotely\.com|remoteok\.com|arc\.dev|"
    r"linkedin\.com|glassdoor\.com|indeed\.com|wellfound\.com|"
    r"nodesk\.co|4dayweek\.io|remote\.com|anywhereremotejobs\.com|"
    r"remotive\.com|workingnomads\.com|startuphub\.ai|jobsbyculture\.com|"
    r"jobs-radar\.com|fwddeploy\.com|aijobs\.(ai|net)|agenticcareers\.co|"
    r"menlovc\.com|startup\.jobs|aillmjobs\.com|arbeitnow\.com|"
    r"relocate\.me|careers\.(bcg|ey)\\.com|"
    r"job-boards\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com|"
    r"wanted\.co\.kr)"
)

# ── Path helpers ──────────────────────────────────────────────────────────────
_FLEET_REPO_ROOT = Path.home() / "steadfaste-fleet"
_HERMES_SKILLS_DIR = Path.home() / ".hermes" / "skills"


def _is_shared_surface_path(path: str) -> bool:
    """True when the target is the public repo or the shared skill lib."""
    if not path:
        return False
    p = str(Path(path).expanduser().resolve())
    repo = str(_FLEET_REPO_ROOT.resolve())
    skills = str(_HERMES_SKILLS_DIR.resolve())
    return (
        p == repo
        or p.startswith(repo + os.sep)
        or p.startswith(skills + os.sep)
        or _is_fleet_worktree_path(Path(p))
    )


def _is_fleet_worktree_path(p: Path) -> bool:
    """True when `p` sits in a linked WORKTREE of the fleet repo."""
    try:
        fleet_git = (_FLEET_REPO_ROOT / ".git").resolve()
    except OSError:
        return False
    for d in (p, *p.parents):
        marker = d / ".git"
        try:
            if marker.is_dir():
                return False
            if not marker.is_file():
                continue
            text = marker.read_text(errors="ignore").strip()
        except OSError:
            return False
        if not text.startswith("gitdir:"):
            return False
        gitdir = Path(text[len("gitdir:"):].strip())
        if not gitdir.is_absolute():
            gitdir = d / gitdir
        try:
            return fleet_git in gitdir.resolve().parents
        except OSError:
            return False
    return False


def _pii_where(content: str, pos: int) -> str:
    """' (line N)' for a match offset — locates the hit WITHOUT echoing it."""
    if pos is None or not isinstance(content, str):
        return ""
    return f" (line {content.count(chr(10), 0, pos) + 1})"


def _is_brain_write(path: str) -> bool:
    """True when path is under ~/brain (knowledge brain tree)."""
    if not path:
        return False
    try:
        brain_root = (Path.home() / "brain").resolve()
    except (OSError, RuntimeError):
        return False
    try:
        target = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    return target == brain_root or brain_root in target.parents


def pii_violation(path: str, content: str, shared: Optional[bool] = None) -> list:
    """Check content for PII violations.

    Returns a list of violation description strings, or an empty list if clean.

    Deny-listed personal identifiers block REGARDLESS of target path.
    Emails, phone numbers, private server URLs and hardcoded home paths
    block only on the SHARED surface (repo + ~/.hermes/skills). `shared`
    overrides the path-derived surface scope (skill_manage writes always
    target ~/.hermes/skills, so their caller passes shared=True).
    """
    if not content:
        return []
    if not isinstance(content, str):
        # Non-text payloads (bytes, dict, list of hunks) cannot be scanned for
        # PII — fail closed rather than treat them as clean.
        return ["non-text content cannot be scanned for PII (expected str)"]

    if shared is None:
        shared = _is_shared_surface_path(path)
    brain = _is_brain_write(path)
    violations = []

    # ── Deny-listed personal identifiers: checked REGARDLESS of target path ──
    for start, end, digest in _pii_sensitive_hits(content):
        if digest in _PII_SENSITIVE_URL_ALLOWED:
            if brain:
                continue
            ctx_start = max(0, start - 60)
            ctx = content[ctx_start:end + 40]
            if _PII_REPO_URL_RE.search(ctx) or _PII_SENSITIVE_OK_RE.search(ctx):
                continue
        violations.append("personal identifier (deny-list entry)"
                          + _pii_where(content, start))
        break  # one report per class is enough

    if not shared:
        return violations

    bad_domains = set()
    first_email = None
    for em in _PII_EMAIL_RE.finditer(content):
        domain = em.group(0).split("@", 1)[1]
        if not _PLACEHOLDER_DOMAIN_RE.match(domain):
            bad_domains.add(domain)
            first_email = em.start() if first_email is None else first_email

    if bad_domains:
        violations.append(
            "real email address(es) on non-placeholder domain(s): "
            + ", ".join(sorted(bad_domains)) + _pii_where(content, first_email)
        )

    # Phone numbers. Canonical UUIDs are removed first.
    if _PII_PHONE_RE.search(_PII_UUID_RE.sub(" ", content)):
        _ph_lines = [i for i, ln in enumerate(content.splitlines(), 1)
                     if _PII_PHONE_RE.search(_PII_UUID_RE.sub(" ", ln))]
        violations.append("phone number" + (
            f" (line {', '.join(map(str, _ph_lines[:5]))})" if _ph_lines else ""))

    # Hardcoded absolute home paths
    _home_m = _HOME_ABS_RE.search(content)
    if _home_m:
        violations.append("hardcoded absolute home path (use ~, $HOME, or Path.home())"
                          + _pii_where(content, _home_m.start()))

    # Private server URLs
    for m in _PII_SERVER_URL_RE.finditer(content):
        host = m.group(1)
        if host.endswith(".internal") or host == "internal":
            violations.append(f"non-public server URL host: {host}" + _pii_where(content, m.start()))
            break
        if not _PLACEHOLDER_DOMAIN_RE.match(host) and not _PUBLIC_HOST_RE.match(host):
            violations.append(f"non-public server URL host: {host}" + _pii_where(content, m.start()))
            break

    return violations
