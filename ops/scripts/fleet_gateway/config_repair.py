#!/usr/bin/env python3
"""Bring live gateway configs up to the current contract, idempotently.

    python3 config_repair.py [--deploy DIR] [--check | --dry-run]

Today's one repair: a `kind: command` backend whose adapter has a self-check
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
  * Only missing keys are added; nothing existing is changed or reordered.
  * Writes are atomic (temp file in the same directory + os.replace) and keep
    the file's mode. Concurrency: if the file changed between our read and our
    write (an operator editing it at the same time), the write is skipped and
    reported rather than overwriting their edit; the next run retries.
  * A config that is not readable JSON is reported and left as it is.
  * The running gateway needs no restart: only the installer reads `doctor`.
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
        for name in unknown:
            print(f"⚠ {path.name}: backend {name!r} has no commands.doctor and no "
                  f"known adapter to derive one from — add it by hand", file=out)
        if not repairs:
            continue
        names = ", ".join(n for n, _ in repairs)
        if mode == "check":
            print(f"✗ {path.name}: commands.doctor missing for {names}", file=out)
            rc = 1
            continue
        if mode == "dry-run":
            print(f"would add commands.doctor to {path.name} ({names})", file=out)
            continue
        apply(cfg, repairs)
        try:
            ok = write_if_unchanged(path, original, cfg)
        except OSError as e:
            print(f"✗ {path.name}: could not write ({e})", file=out)
            rc = 1
            continue
        if ok:
            print(f"✓ {path.name}: added commands.doctor ({names})", file=out)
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
