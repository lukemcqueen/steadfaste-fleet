#!/usr/bin/env python3
"""Bring live gateway configs up to the current contract, idempotently.

    python3 config_repair.py [--deploy DIR] [--check | --dry-run]

Two repairs. (1) A pi backend still on the shipped legacy command (the bare pi
binary) moves to `pi_control.py turn`, which is what shows progress. Only that
exact shape is upgraded: any extra argument, other session/model flags or output
mode means an operator chose it, and it is left alone. The old binary is kept as
env.PI_BIN and the previous file as <name>.before-repair.

(2) A `kind: command` backend whose adapter has a self-check
(pi_control.py / claude_control.py `doctor`) but whose config predates it gets
`commands.doctor`. install-gateway-agent.sh --check runs that doctor to catch a
broken CLI before a bot is (re)loaded; a config without one is only warned
about, so the hosts installed before 2026-12-07 never had the check.

The doctor argv is DERIVED from the backend's own `commands.compact` argv, so it
reuses exactly the interpreter and adapter path this host already runs (macOS
/usr/bin/python3 + /Users/..., Linux /usr/bin/python3 + /home/...). A backend
whose adapter is unknown, or with no compact command to derive from, is left
alone and reported: nothing is invented.

Contract:
  * Configs are ~/.steadfaste-fleet/gateway.yaml and gateway-*.yaml (JSON
    content, despite the name). *.example.yaml files are never touched.
  * Only missing keys are added, except the legacy pi command in (1); nothing an
    operator customised is changed or reordered.
  * Writes are atomic (temp file in the same directory + os.replace) and keep
    the file's mode. Concurrency: if the file changed between our read and our
    write (an operator editing it at the same time), the write is skipped and
    reported rather than overwriting their edit; the next run retries.
  * A config that is not readable JSON is reported and left as it is.
  * The daemon reads its config at startup: after (1) a running gateway must be
    restarted (fleet-update and `fleet-doctor --fix` do that). (2) needs none.
Exit codes: 0 = nothing to do or repaired; 1 = --check found configs needing a
repair, or a config could not be read/written.
Stdlib only: fleet-update runs it with whatever python3 the host has.
Tested by tests/test_gateway_config_repair.py.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

# adapter script basename -> the doctor's description (both adapters implement
# `doctor`: run the CLI's --version, exit 3 when it cannot run).
ADAPTERS = {
    "pi_control.py": "self-check: is the pi CLI runnable? (runs `pi --version`)",
    "claude_control.py": "self-check: is the claude CLI runnable? (runs `claude --version`)",
}
# The adapters bound their own `--version` probe at 30s; the outer limit must
# exceed it, or a slow-but-working CLI would read as a timed-out doctor.
DOCTOR_TIMEOUT_S = 45


def live_configs(deploy: Path) -> list[Path]:
    out = []
    for p in sorted(deploy.glob("gateway*.yaml")):
        if ".example" in p.name or not p.is_file():
            continue
        if p.name == "gateway.yaml" or p.name.startswith("gateway-"):
            out.append(p)
    return out


def doctor_for(backend: dict) -> dict | None:
    """The doctor command for this backend, or None when it cannot be derived."""
    compact = ((backend.get("commands") or {}).get("compact") or {}).get("argv") or []
    if len(compact) < 2:
        return None
    script = str(compact[1])
    desc = ADAPTERS.get(os.path.basename(script))
    if desc is None:
        return None
    return {"argv": [str(compact[0]), script, "doctor"],
            "timeout_s": DOCTOR_TIMEOUT_S, "description": desc}


def turn_upgrade(backend: dict) -> dict | None:
    """Keys to set on a legacy pi backend, or None when it is not exactly legacy."""
    command = backend.get("command")
    if not (backend.get("kind") == "command" and backend.get("name") == "pi"
            and isinstance(command, list) and len(command) == 1
            and os.path.basename(str(command[0])) == "pi"):
        return None
    if (backend.get("session_args") not in (None, ["--session-id", "{session_id}"])
            or backend.get("model_args") not in (None, [], ["--model", "{model}"])
            or backend.get("output") not in (None, "raw")):
        return None
    compact = ((backend.get("commands") or {}).get("compact") or {}).get("argv") or []
    if len(compact) < 2 or os.path.basename(str(compact[1])) != "pi_control.py":
        return None
    script = Path(str(compact[1]))
    try:                       # never point at an adapter that has no `turn` yet
        if "def cmd_turn" not in script.read_text(encoding="utf-8"):
            return None
    except OSError:
        return None
    new = {"command": [str(compact[0]), str(script), "turn"],
           "stream": True, "stream_stderr": True}
    if os.path.isabs(str(command[0])) and "PI_BIN" not in (backend.get("env") or {}):
        new["env"] = {**(backend.get("env") or {}), "PI_BIN": str(command[0])}
    return new


def pending(cfg: dict) -> list[str]:
    """What a repair run would change, for the doctor."""
    out = [f"{n}: commands.doctor missing" for n, _ in plan(cfg)[0]]
    out += [f"{b.get('name')}: legacy command, no progress messages"
            for b in cfg.get("backends") or [] if isinstance(b, dict) and turn_upgrade(b)]
    return out


def plan(cfg: dict) -> tuple[list[tuple[str, dict]], list[str]]:
    """(repairs to make, backends that need one but cannot be derived)."""
    repairs, unknown = [], []
    for b in cfg.get("backends") or []:
        if not isinstance(b, dict) or b.get("kind") != "command":
            continue
        if (b.get("commands") or {}).get("doctor"):
            continue
        name = str(b.get("name") or "?")
        doc = doctor_for(b)
        if doc is None:
            unknown.append(name)
        else:
            repairs.append((name, doc))
    return repairs, unknown


def apply(cfg: dict, repairs: list[tuple[str, dict]]) -> None:
    by_name = dict(repairs)
    for b in cfg.get("backends") or []:
        if isinstance(b, dict) and b.get("kind") == "command":
            doc = by_name.get(str(b.get("name") or "?"))
            if doc is not None and not (b.get("commands") or {}).get("doctor"):
                b.setdefault("commands", {})["doctor"] = doc


def write_private(path: Path, data: bytes, mode: int) -> None:
    """A copy that is never wider than owner-only until it holds `mode`."""
    if path.is_symlink() or path.exists():
        path.unlink()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    os.chmod(path, mode)


def write_if_unchanged(path: Path, original: bytes, cfg: dict) -> bool:
    """Atomic replace, only if the file still holds what we read."""
    data = (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode()
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if path.read_bytes() != original:       # edited meanwhile: do not clobber
            os.unlink(tmp)
            return False
        os.replace(tmp, path)
        return True
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def run(deploy: Path, mode: str, out=sys.stdout) -> int:
    rc = 0
    for path in live_configs(deploy):
        try:
            original = path.read_bytes()
            cfg = json.loads(original)
        except (OSError, ValueError) as e:
            print(f"✗ {path.name}: not readable JSON ({e}) — left as it is", file=out)
            rc = 1
            continue
        repairs, unknown = plan(cfg)
        upgrades = [(b, new) for b in cfg.get("backends") or []
                    if isinstance(b, dict) and (new := turn_upgrade(b))]
        for name in unknown:
            print(f"⚠ {path.name}: backend {name!r} has no commands.doctor and no "
                  f"known adapter to derive one from — add it by hand", file=out)
        if not repairs and not upgrades:
            continue
        what = "; ".join(pending(cfg))
        if mode == "check":
            print(f"✗ {path.name}: {what}", file=out)
            rc = 1
            continue
        if mode == "dry-run":
            print(f"would repair {path.name} ({what})", file=out)
            continue
        apply(cfg, repairs)
        for backend, new in upgrades:
            backend.update(new)
        if upgrades:
            backup = path.with_name(path.name + ".before-repair")
            try:
                write_private(backup, original, path.stat().st_mode & 0o7777)
            except OSError as e:
                print(f"✗ {path.name}: could not back it up ({e}) — left as it is", file=out)
                rc = 1
                continue
        try:
            ok = write_if_unchanged(path, original, cfg)
        except OSError as e:
            print(f"✗ {path.name}: could not write ({e})", file=out)
            rc = 1
            continue
        if ok:
            print(f"✓ {path.name}: repaired ({what})", file=out)
        else:
            print(f"⚠ {path.name}: changed while repairing — skipped, "
                  f"the next update retries", file=out)
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--deploy", default=os.environ.get(
        "FLEET_DEPLOY_HOME", str(Path.home() / ".steadfaste-fleet")))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="report only; exit 1 if a repair is due")
    g.add_argument("--dry-run", action="store_true", help="say what would change")
    a = ap.parse_args(argv)
    deploy = Path(a.deploy)
    if not deploy.is_dir():
        print(f"no deploy directory at {deploy} — nothing to repair")
        return 0
    return run(deploy, "check" if a.check else "dry-run" if a.dry_run else "apply")


if __name__ == "__main__":
    sys.exit(main())
