#!/usr/bin/env python3
"""Claude Code PreToolUse hook (matcher: Bash): refuse typed git hook skips.

Claude Code sessions have no Hermes governance enforcer, so before this hook nothing stopped a
Claude Code agent from running `git push --no-verify` or `git -c core.hooksPath=/dev/null
commit`. This hook asks the SAME detector the enforcer uses —
~/.steadfaste-fleet/scripts/lib/git-hook-bypass.py (contract and residuals in its docstring) —
and denies the Bash call when it reports a skip. Cycle 11598; operator directive event #452,
scope decision event #455.

Fail closed (ADV-11598-30/62): Claude Code treats a hook that exits non-zero other than 2 as a
NON-blocking error and runs the command anyway. Two layers map every failure to exit 2:
  1. inside Python, the whole entrypoint (stdin, JSON, detector load, judging) is wrapped;
  2. the INSTALLED command is `<python> <this file> || exit 2`, which also covers what Python
     cannot catch itself: a syntax error in this file, an import failure at module level, or a
     missing interpreter (127).
If the detector cannot be loaded or raises, the coarse pattern below decides (refuse on match).

VOLUME GUARD (operator 2026-12-24, after volumes holding project data were proposed for deletion
as "unused"; loop-governance cycle 17543): this hook also refuses Docker volume removal and prune, system prune with volumes,
and compose down/rm with -v. A volume with no container attached is not thereby unused. The
guard directs the agent to preserve the data and report the blocked action. It
uses the detector's shell lexer. A typed-command guard, not a sandbox: scripts, Makefiles, the
Docker API and the Desktop UI are not seen, nor are
anonymous volumes removed with a container (`rm -v`).

Install (idempotent; other hooks kept):
    python3 no-verify-hook.py --install ~/.claude/settings.json "python3 <deployed path> || exit 2"
Wired by ops/scripts/install/install-claude-governance.sh; deployed by fleet-update.sh to
~/.steadfaste-fleet/harnesses/claude-code/no-verify-hook.py.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Optional, TextIO

DETECTOR = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "git-hook-bypass.py"

# Same coarse fallback as plugins/governance-enforcer/__init__.py (_GIT_BYPASS_FALLBACK);
# tests/test_no_verify_consumers.py asserts the two stay identical.
FALLBACK = re.compile(
    r"GIT_CONFIG|GIT_DIR|GIT_COMMON_DIR"
    r"|\b(?:export|declare\s+-x|typeset\s+-x|unset)\s+(?:HOME|XDG_CONFIG_HOME)\b"
    r"|(?:^|[^A-Za-z0-9_])git(?:[^A-Za-z0-9_]|$)[\s\S]*?(?:--no-v|hookspath|--git-dir|include\.|"
    r"includeif|alias\.|commit-tree|send-pack|fast-import|mktag|update-ref|hash-object|"
    r"stash\s+(?:create|store)|\breplace\b)"
    r"|(?:\bHOME=|XDG_CONFIG_HOME=|\benv\s+-[iu]|\bsudo\b)[\s\S]*?(?:^|[^A-Za-z0-9_])git(?:[^A-Za-z0-9_]|$)"
    r"|(?:^|[^A-Za-z0-9_])git(?:[^A-Za-z0-9_]|$)[^;&|\n]*\bcommit\b[^;&|\n]*\s-[a-zA-Z]*n",
    re.IGNORECASE,
)


def load_detector(path: Path = DETECTOR) -> Any:
    import importlib.util
    spec = importlib.util.spec_from_file_location("git_hook_bypass", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no loader for {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def judge(command: str, cwd: str, detector: Any = None,
          detector_path: Path = DETECTOR) -> Optional[str]:
    """Reason to refuse, or None. Never raises for a detector problem: falls back closed."""
    if not command:
        return None
    try:
        mod = detector if detector is not None else load_detector(detector_path)
        return mod.find_bypass(command, cwd=cwd or None)
    except Exception as exc:  # noqa: BLE001 — a broken detector must not open the gate
        if FALLBACK.search(command):
            return ("command resembles a git hook skip and the precise check failed "
                    f"({type(exc).__name__}: {exc})")
        return None


_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "su"}
_SSH_OPTIONS = {"-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L",
                "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"}
VOLUME_FALLBACK = re.compile(
    r"(?:docker|podman)[\s\S]*?(?:\bvolume\b[^;&|\n]*?\b(?:rm|remove|prune)\b|--volumes\b"
    r"|\b(?:down|rm)\b[^;&|\n]*\s-[a-z]*v)")


def _removes_volumes(flag: str) -> bool:
    name, _, value = flag.partition("=")
    if value.lower() in ("false", "0"):
        return False
    return name == "--volumes" or bool(re.fullmatch(r"-[a-z]*v[a-z]*", name))


_DOCKER_OPTIONS = {"--config", "-c", "--context", "-H", "--host", "-l", "--log-level",
                   "--tlscacert", "--tlscert", "--tlskey", "--connection", "--url",
                   "--identity", "--log-format", "--root", "--runroot", "--runtime"}
_COMPOSE_OPTIONS = {"-p", "--project-name", "-f", "--file", "--project-directory",
                    "--env-file", "--profile", "--ansi", "--parallel", "--progress"}
_WRAPPER_OPTIONS = {
    "sudo": {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "-D", "-r", "-t", "-U", "-T"},
    "doas": {"-u", "-C"},
    # Bare GNU -i and --replace have optional attached values, never a separate operand.
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a",
              "--max-args", "--max-procs", "--max-lines", "--delimiter", "--arg-file"},
    "env": {"-u", "--unset", "-C", "--chdir", "-P", "-S", "--split-string"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "gtimeout": {"-s", "--signal", "-k", "--kill-after"},
    "command": set(), "exec": set(), "nohup": set(), "nice": {"-n", "--adjustment"},
}


def _after_options(args: list, takes_value: set) -> list:
    """Skip leading options and their separate values, preserving the command tail."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--":
            return args[i + 1:]
        i += 2 if args[i] in takes_value else 1
    return args[i:]


def _command_words(values: list, nested: list) -> list:
    """Unwrap command prefixes only. Arguments to echo, printf and grep are data."""
    while values:
        head = values[0].rsplit("/", 1)[-1]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", values[0]) or head in ("!", "{", "if", "then", "do", "else"):
            values = values[1:]
        elif head in _WRAPPER_OPTIONS:
            if head == "env":
                index = 1
                while index < len(values):
                    arg = values[index]
                    if arg == "--":
                        break
                    if arg in ("-S", "--split-string"):
                        nested.append(" ".join(values[index + 1:]))
                        return []
                    if arg.startswith(("--split-string=", "-S")):
                        split = arg.partition("=")[2] if arg.startswith("--") else arg[2:]
                        nested.append(" ".join([split, *values[index + 1:]]))
                        return []
                    if not arg.startswith("-") and "=" not in arg:
                        break
                    index += 2 if arg in _WRAPPER_OPTIONS["env"] else 1
            values = _after_options(values[1:], _WRAPPER_OPTIONS[head])
            if head in ("timeout", "gtimeout"):
                values = values[1:]  # duration
        else:
            break
    return values


def _docker_verdict(tool: str, args: list) -> Optional[str]:
    command = args if tool == "docker-compose" else _after_options(args, _DOCKER_OPTIONS)
    if tool != "docker-compose":
        # Docker's persistent options are accepted on either side of the group.
        action = _after_options(command[1:], _DOCKER_OPTIONS)
        if command[:1] == ["volume"] and action and action[0] in ("rm", "remove", "prune"):
            return f"{tool} volume {action[0]} deletes volume data"
        if command[:1] == ["system"] and action[:1] == ["prune"] and any(
                f.startswith("--volumes") and _removes_volumes(f) for f in action[1:]):
            return f"{tool} system prune with volumes deletes volume data"
        if command[:1] != ["compose"]:
            return None
        command = command[1:]
    compose = _after_options(command, _COMPOSE_OPTIONS | _DOCKER_OPTIONS)
    if compose and compose[0] in ("down", "rm") and any(_removes_volumes(f) for f in compose[1:]):
        return f"{tool} compose down/rm with -v deletes volume data"
    return None


def _shell_whitespace(text: str) -> str:
    escapes = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
    return re.sub(r"\\([ntr\\])", lambda match: escapes[match[1]], text)


def _printf_text(args: list) -> str:
    """Expand literal %s and %b arguments in order, including a repeated format."""
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        return ""
    fmt = _shell_whitespace(args[0])
    slots = len(re.findall(r"%[sb]", fmt))
    if not slots:
        return fmt
    values = args[1:]
    output = []
    for start in range(0, max(1, len(values)), slots):
        fields = iter(values[start:start + slots])
        def substitute(match):
            value = next(fields, "")
            return _shell_whitespace(value) if match[0] == "%b" else value

        output.append(re.sub(r"%[sb]", substitute, fmt))
    return "".join(output)


def _shell_command(name: str, args: list) -> Optional[str]:
    """Return only the inline script. None means a shell reading standard input."""
    if name == "su":
        for index, arg in enumerate(args):
            if arg in ("-c", "--command"):
                return args[index + 1] if index + 1 < len(args) else ""
            if arg.startswith("--command="):
                return arg.partition("=")[2]
        return None
    options = iter(args)
    for arg in options:
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            next(options, None)
        elif arg == "--":
            return "" if next(options, None) is not None else None
        elif re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
            return next(options, "")
        elif not arg.startswith(("-", "+")):
            return ""  # Script file. Its positional arguments are data.
    return None


def find_volume_delete(command: str, lex: Any, depth: int = 0) -> Optional[str]:
    if depth > 8:
        return "command nests too deeply to verify"
    for seg in lex(command):
        nested = [inner for w in seg.words for inner in w.subst]
        values = _command_words([w.value for w in seg.words], nested)
        name = values[0].rsplit("/", 1)[-1] if values else ""
        if name in ("docker", "podman", "docker-compose"):
            reason = _docker_verdict(name, values[1:])
            if reason:
                return reason
        # These interpreters concatenate their arguments before running a shell.
        if name == "ssh":
            remote = _after_options(values[1:], _SSH_OPTIONS)
            nested.append(" ".join(remote[1:]))  # skip destination
        elif name == "eval":
            nested.append(" ".join(values[1:]))
        elif name == "watch":
            nested.append(" ".join(_after_options(values[1:], {"-n", "--interval"})))
        elif name in _SHELLS:
            script = _shell_command(name, values[1:])
            if script is not None:
                nested.append(script)
            else:
                nested.extend(seg.heredocs)
            source: Any = seg.piped_from if script is None else None
            while source is not None:  # text piped into the shell is run by it too
                producer = _command_words([w.value for w in source.words], nested)
                if producer and producer[0].rsplit("/", 1)[-1] == "echo":
                    start = 1
                    while start < len(producer) and re.fullmatch(r"-[neE]+", producer[start]):
                        start += 1
                    options = "".join(producer[1:start])
                    text = " ".join(producer[start:])
                    nested.append(_shell_whitespace(text) if options.rfind("e") > options.rfind("E") else text)
                elif producer and producer[0].rsplit("/", 1)[-1] == "printf":
                    nested.append(_printf_text(producer[1:]))
                else:
                    nested += [w.value for w in source.words if re.search(r"\s", w.value)]
                nested += list(source.heredocs)
                source = source.piped_from
        for inner in nested:
            reason = find_volume_delete(inner, lex, depth + 1)
            if reason:
                return reason
    return None


def judge_volume(command: str, detector: Any = None,
                 detector_path: Path = DETECTOR) -> Optional[str]:
    """Reason to refuse a volume deletion, or None. Falls back closed like judge()."""
    try:
        mod = detector if detector is not None else load_detector(detector_path)
        return find_volume_delete(command, mod.lex)
    except Exception as exc:  # noqa: BLE001 — a broken lexer must not open the gate
        if VOLUME_FALLBACK.search(command):
            return ("command resembles a Docker volume deletion and the precise check failed "
                    f"({type(exc).__name__}: {exc})")
        return None


def volume_payload(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": (
            "DOCKER VOLUME DELETION REFUSED — " + reason + ". An unattached volume is not "
            "proof the data is unused. Preserve the volumes and report the blocked action."),
    }}


def deny_payload(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": (
            "GIT HOOK SKIP REFUSED — " + reason + ". No hook skip is tolerated "
            "(--no-verify in any spelling, commit -n, hooksPath/include/alias/GIT_CONFIG_*/"
            "GIT_DIR/HOME overrides, hook-free plumbing). Run the normal command and fix what "
            "the hooks report."),
    }}


def handle(payload: dict, out: TextIO, detector: Any = None,
           detector_path: Path = DETECTOR) -> int:
    if payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "")
    reason = judge(command, str(payload.get("cwd") or ""), detector, detector_path)
    if reason:
        out.write(json.dumps(deny_payload(reason)) + "\n")
        return 0
    reason = judge_volume(command, detector_path=detector_path)
    if reason:
        out.write(json.dumps(volume_payload(reason)) + "\n")
    return 0


def merge_settings(settings: dict, command: str) -> dict:
    """Add (or re-point) this hook under PreToolUse/Bash; keep every other hook."""
    hooks = settings.setdefault("hooks", {})
    entries = [
        e for e in hooks.get("PreToolUse", [])
        if not any("no-verify-hook.py" in str(h.get("command", "")) for h in e.get("hooks", []))
    ]
    entries.append({"matcher": "Bash", "hooks": [{"type": "command", "command": command}]})
    hooks["PreToolUse"] = entries
    return settings


def is_installed(settings: dict) -> bool:
    for e in (settings.get("hooks") or {}).get("PreToolUse", []):
        if e.get("matcher") in ("Bash", "*", "") and any(
                "no-verify-hook.py" in str(h.get("command", "")) for h in e.get("hooks", [])):
            return True
    return False


def main(argv: list) -> int:
    if argv[:1] == ["--install"]:
        settings_path = Path(argv[1]).expanduser()
        command = argv[2]
        data = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(merge_settings(data, command), indent=2) + "\n")
        print(f"no-verify hook registered in {settings_path}")
        return 0
    payload = json.loads(sys.stdin.read() or "{}")
    return handle(payload, sys.stdout)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — every failure blocks (exit 2), never allows
        sys.stderr.write(f"no-verify hook failed closed: {type(exc).__name__}: {exc}\n")
        sys.exit(2)
