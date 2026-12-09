"""Safe read-modify-write of Claude Code's ~/.claude/settings.json (cycle 12108).

Every fleet step that merges into a user's Claude settings goes through this module, so all of
them share one contract:

  * STRICT LOAD — a file that is unreadable, not JSON, or not a JSON object raises
    SettingsError and is left untouched. It is never treated as {} and overwritten: that
    silently replaced a user's settings with a fleet-only file.
  * TYPED CONTAINERS — child() / child_list() return the nested object/list, creating it when
    absent and raising SettingsError when the key holds the wrong type, instead of crashing
    on .append or discarding the user's value.
  * ATOMIC WRITE — temp file in the same directory, fsync, os.replace, so a crash or a full
    disk can never leave a truncated settings.json. The file's mode is kept (a new file is
    0600: it can hold tokens in "env").
  * BACKUP ONLY ON CHANGE — <file>.bak.<suffix> holds the previous content, taken only when
    something actually changes, so a second run never overwrites the last real backup with
    an identical copy.

Stdlib only; Python 3.8+. Used by install-claude-governance.sh (MCP approvals) and
install-claude-usage-defaults.sh, from the repo (ops/scripts/lib) and when deployed
(~/.steadfaste-fleet/scripts/lib) — fleet-update.sh registers it.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile

__all__ = ["SettingsError", "load", "child", "child_list", "save"]


class SettingsError(Exception):
    """The settings file cannot be merged safely; it has been left untouched."""


def load(path: str) -> dict:
    """The settings object at *path*, or {} when the file does not exist."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise SettingsError(f"cannot parse {path} ({exc}); left untouched") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"{path} is not a JSON object; left untouched")
    return data


def child(data: dict, key: str, where: str = "settings") -> dict:
    """data[key] as an object, created when absent."""
    val = data.get(key)
    if val is None:
        val = data[key] = {}
    if not isinstance(val, dict):
        raise SettingsError(f'"{key}" in {where} is not an object; left untouched')
    return val


def child_list(data: dict, key: str, where: str = "settings") -> list:
    """data[key] as a list, created when absent."""
    val = data.get(key)
    if val is None:
        val = data[key] = []
    if not isinstance(val, list):
        raise SettingsError(f'"{key}" in {where} is not a list; left untouched')
    return val


def save(path: str, data: dict, backup_suffix: str) -> bool:
    """Write *data* atomically if it differs from what is on disk. True when written."""
    new = json.dumps(data, indent=2) + "\n"
    exists = os.path.exists(path)
    if exists:
        try:
            with open(path, encoding="utf-8") as f:
                if json.load(f) == data:
                    return False
        except (OSError, ValueError):
            pass  # load() already vetted it; a race just means we write
    d = os.path.dirname(path) or "."
    try:
        os.makedirs(d, exist_ok=True)
        mode = stat.S_IMODE(os.stat(path).st_mode) if exists else 0o600
        if exists:
            shutil.copy2(path, f"{path}.bak.{backup_suffix}")
        fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except OSError as exc:
        raise SettingsError(f"cannot write {path} ({exc}); the previous file is intact") from exc
    return True
