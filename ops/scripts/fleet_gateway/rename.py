#!/usr/bin/env python3
"""Rename the old generic `gateway.yaml` and its chat state for its agent.

File work only; the jobs are moved by ops/scripts/lib/fleet-services.sh.

    rename.py agent  <deploy>   print the agent gateway.yaml serves
    rename.py copy   <deploy>   write gateway-<agent>.yaml and its state files
    rename.py commit <deploy>   put the originals away
    rename.py abort  <deploy>   delete the copies; originals are as they were

Originals are never edited. A journal names the copies, so a run that was
interrupted can be finished or undone. Python 3.9, stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
OLD_CONFIG = "gateway.yaml"  # old name


def _dirs(deploy: Path) -> tuple:
    return deploy / "state", deploy / "state" / "old-services"


def journal_path(deploy: Path) -> Path:
    return _dirs(deploy)[1] / "gateway-primary.journal"


def _config(deploy: Path) -> dict:
    cfg = json.loads((deploy / OLD_CONFIG).read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("top level is not an object")
    return cfg


def agent_name(cfg: dict) -> str:
    """The backend routing sends to by default, else the first backend."""
    names = [b.get("name") if isinstance(b, dict) else b for b in cfg.get("backends") or []]
    names = [str(n) for n in names if n]
    default = str((cfg.get("routing") or {}).get("default") or "")
    name = default if default in names else (names[0] if names else "")
    if not NAME.fullmatch(name):
        raise ValueError(f"cannot name this gateway: backend name {name!r}")
    return name


def _state_files(deploy: Path, agent: str) -> list:
    """(old, new) for the books a gateway without state_namespace keeps."""
    state = _dirs(deploy)[0]
    pairs = [(state / f"gateway-{kind}.json", state / f"gateway-{agent}-{kind}.json")
             for kind in ("sessions", "models", "restarts")]
    pairs.append((deploy / "paired_chats.json", deploy / f"paired_chats-{agent}.json"))
    return [(old, new) for old, new in pairs if old.is_file()]


def _journal(deploy: Path) -> dict:
    return json.loads(journal_path(deploy).read_text(encoding="utf-8"))


def copy(deploy: Path) -> str:
    cfg = _config(deploy)
    agent = agent_name(cfg)
    target = deploy / f"gateway-{agent}.yaml"
    pairs = [] if cfg.get("state_namespace") else _state_files(deploy, agent)
    new_files = [target] + [new for _, new in pairs]
    taken = [p.name for p in new_files if p.exists()]
    if taken:
        raise ValueError(f"already there, so nothing was renamed: {', '.join(taken)}")
    journal = journal_path(deploy)
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({
        "agent": agent,
        "originals": [str(deploy / OLD_CONFIG)] + [str(old) for old, _ in pairs],
        "copies": [str(p) for p in new_files],
    }), encoding="utf-8")
    for old, new in pairs:
        shutil.copy2(old, new)
    # The config holds what the operator set; only add the namespace.
    if not cfg.get("state_namespace"):
        cfg["state_namespace"] = agent
    mode = (deploy / OLD_CONFIG).stat().st_mode & 0o777
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    os.chmod(target, mode)
    return agent


def commit(deploy: Path) -> None:
    kept = _dirs(deploy)[1]
    for original in map(Path, _journal(deploy)["originals"]):
        if original.is_file():
            os.replace(original, kept / original.name)
    journal_path(deploy).unlink()


def abort(deploy: Path) -> None:
    if not journal_path(deploy).is_file():
        return
    record = _journal(deploy)
    for made in map(Path, record["copies"]):
        if made.is_file():
            made.unlink()
    journal_path(deploy).unlink()


def main(argv: list) -> int:
    if len(argv) != 2 or argv[0] not in ("agent", "copy", "commit", "abort"):
        print(__doc__, file=sys.stderr)
        return 2
    verb, deploy = argv[0], Path(argv[1])
    try:
        if verb == "agent":
            if journal_path(deploy).is_file():
                print(_journal(deploy)["agent"])
            else:
                name = agent_name(_config(deploy))
                if (deploy / f"gateway-{name}.yaml").exists():
                    raise ValueError(f"gateway-{name}.yaml is already there; "
                                     f"remove whichever of it and {OLD_CONFIG} is not in use")
                print(name)
        elif verb == "copy":
            print(copy(deploy))
        elif verb == "commit":
            commit(deploy)
        else:
            abort(deploy)
    except (OSError, ValueError, KeyError) as e:
        print(f"✗ {OLD_CONFIG}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
