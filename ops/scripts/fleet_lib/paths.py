#!/usr/bin/env python3
"""
fleet_lib/paths.py — Path setup helper (canonical, Hermes-independent).

Canonical home of the path logic in hermes_paths.py. Moved so no fleet component
requires the Hermes runtime to resolve it. `hermes_paths` remains as a thin
re-export shim (see component-hermes-separation.md S1a).

Adds the canonical scripts directory to sys.path so that scripts in
subdirectories (ops/offline/, ops/services/, etc.) can import shared modules
like fleet_lib.models regardless of where they're deployed.

Usage at the top of any script that imports from the scripts dir:

    from fleet_lib.paths import ensure_scripts_path
    ensure_scripts_path()
    from fleet_lib.models import get_model
"""

import os
import sys
from pathlib import Path


def ensure_scripts_path() -> None:
    """Add the scripts directory to sys.path if not already present.

    Works both in-repo (ops/offline/, ops/services/, mcp-servers/) and at
    deployment (~/.steadfaste-fleet/scripts). This module now lives at
    ops/scripts/fleet_lib/, so the canonical scripts dir (ops/scripts) is
    its parent — NOT the old hermes_paths.py location where `scripts` was a
    sibling of this module's dir.
    """
    fleet_lib_dir = Path(__file__).resolve().parent      # .../ops/scripts/fleet_lib
    # Check both the repo layout and the deployed layout.
    candidates = [
        fleet_lib_dir.parent,              # ops/scripts/         (in-repo, canonical)
        Path.home() / ".steadfaste-fleet" / "scripts",
    ]
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_dir() and str(resolved) not in sys.path:
            sys.path.insert(0, str(resolved))


# ── Resolving a REPO-RELATIVE resource, in-repo or deployed ──────────────
#
# The deployed path of a repo file CANNOT be derived from the repo path. The
# deploy map is per-file: of 289 register() calls in fleet-update.sh, 192 follow
# no rule —
#
#     ops/scripts/manage/task-db.py            -> scripts/task-db.py
#     ops/scripts/manage/agent-no-verify-audit.py -> scripts/manage/agent-...
#     mcp-servers/task-mcp.py                  -> scripts/task-mcp.py
#
# so any guess (strip `ops/`, strip a subdir, try a short list) resolves in the
# repo and FAILS AFTER A DEPLOY, on a host, far from the edit. Every component
# used to hand-roll its own guess — task-mcp tried four paths, loop-gov two (the
# first of which, <deploy>/tools/ops/scripts/judgment.py, exists in NEITHER
# layout), fleet-context-mcp two.
#
# The fix is to stop guessing. fleet-update.sh already holds the mapping as data
# (its register() map), so it WRITES it out as `deploy-manifest.tsv` and these
# functions READ it. One source of truth: the register() lines.
#
# Use these. Never hand-roll a candidate list: pass the repo-relative path you
# would write in the repo.

_MANIFEST_NAME = "deploy-manifest.tsv"


def _repo_roots():
    """Ancestors that look like the repo (they hold `ops/scripts/`)."""
    return [p for p in Path(__file__).resolve().parents
            if (p / "ops" / "scripts").is_dir()]


def read_manifest(path) -> dict:
    """Parse a ``deploy-manifest.tsv`` into a repo-path → deployed-path map."""
    mapping = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) == 2:
            mapping[parts[0]] = parts[1]
    return mapping


def deploy_manifest():
    """The generated repo-path → deployed-path map, or {} when absent.

    Written by fleet-update.sh. Absent in the repo (where the paths are already
    correct) and on a host that has never been deployed.
    """
    for parent in Path(__file__).resolve().parents:
        manifest = parent / _MANIFEST_NAME
        if manifest.is_file():
            return read_manifest(manifest)
    return {}


def resolve_repo_resource(rel: str):
    """Resolve a REPO-RELATIVE path (e.g. ``ops/scripts/judgment.py``) here.

    REPO layout: the path as written, from the repo root.
    DEPLOYED layout: looked up in ``deploy-manifest.tsv`` — never guessed.

    Returns ``None`` when the resource is absent. Callers must treat that as a
    LOUD error, never a silent skip, and should report
    :func:`repo_resource_candidates` so the message says where it looked.
    """
    rel_path = Path(rel)
    for root in _repo_roots():
        candidate = root / rel_path
        if candidate.is_file():
            return candidate
    deployed = deploy_manifest().get(rel)
    if deployed:
        candidate = Path(deployed)
        if candidate.is_file():
            return candidate
    return None


def repo_resource_candidates(rel: str) -> list:
    """Every path :func:`resolve_repo_resource` would have tried, in order.

    Exists so a failure can say *where* it looked instead of only *that* it
    failed — the difference between a one-line fix and a hunt.
    """
    out = [root / Path(rel) for root in _repo_roots()]
    deployed = deploy_manifest().get(rel)
    out.append(Path(deployed) if deployed
               else Path(f"<{_MANIFEST_NAME}: no entry for {rel!r}>"))
    return out


# ── Eval mode: FLEET_EVAL_ROOT (docs/design/eval-mode.md) ────────────────
#
# One env var turns eval mode on for a process. It names a directory that plays
# the role of ~/.steadfaste-fleet for STATE, so the arena can run the governance
# loop for a contestant without touching the operator's real fleet state. Code is
# still found where it is (this file's location), so any fleet commit can be
# evaluated. Unset, every function below returns exactly today's paths.


class EvalRootRefused(ValueError):
    """FLEET_EVAL_ROOT names a location eval mode must not use. Fail closed: a
    process with a refused eval root must not start, never fall back to real state."""


def passwd_home() -> Path:
    """The REAL home, from the password database — never $HOME, which the arena
    launcher sets to the eval root and an agent may have changed."""
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def code_tree() -> Path:
    """The fleet code tree this module belongs to: the repo root in the repo
    layout (the ancestor holding ops/scripts), else the deploy root."""
    roots = _repo_roots()
    if roots:
        return roots[0]
    return Path(__file__).resolve().parent.parent.parent


def _chain_ids(p: Path) -> set:
    """(st_dev, st_ino) of p and every existing ancestor: the filesystem's own
    identity, which a case variant on a case-insensitive volume cannot dodge."""
    ids = set()
    for a in (p, *p.parents):
        try:
            st = os.stat(a)
        except OSError:
            continue
        ids.add((st.st_dev, st.st_ino))
    return ids


def _ident(p: Path):
    try:
        st = os.stat(p)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _overlaps(root: Path, loc: Path) -> bool:
    """root is loc, is inside loc, or contains loc (both already resolved).

    Three tests, any one refuses (fail closed): exact path components; the same
    compared case-folded (macOS volumes are case-insensitive by default, and
    resolve() does not canonicalise case, so ~/.Steadfaste-Fleet IS
    ~/.steadfaste-fleet); and file identity (dev, inode) along both ancestor
    chains, for paths that exist. Case folding may over-refuse on a
    case-sensitive volume; that is the safe direction."""
    if root == loc or loc in root.parents or root in loc.parents:
        return True
    rf, lf = Path(str(root).casefold()), Path(str(loc).casefold())
    if rf == lf or lf in rf.parents or rf in lf.parents:
        return True
    r_id, l_id = _ident(root), _ident(loc)
    if l_id is not None and l_id in _chain_ids(root):    # loc is root, or contains it
        return True
    if r_id is not None and r_id in _chain_ids(loc):     # root contains loc
        return True
    return False


def eval_root(env=None, passwd_home=None, code_tree=None):
    """``FLEET_EVAL_ROOT`` resolved, or None when unset. Raises EvalRootRefused.

    THE refusal order (the single statement of it, design Fleet side §1):
      1. not set (absent) -> None, eval mode off;
      2. set but empty/whitespace, or not an existing directory owned by the caller;
      3. is, is inside, or contains (symlinks followed), in this order:
         a. <real home>/.steadfaste-fleet   b. <real home>/.hermes
         c. <real home>/steadfaste-fleet    d. FLEET_DEPLOY_HOME and
            FLEET_EVAL_REFUSE_DEPLOY_HOME    e. the fleet code tree
         f. FLEET_SESSION_REPO (the governed repo).
    When a path falls under several locations the first match names the error.
    """
    env = os.environ if env is None else env
    if "FLEET_EVAL_ROOT" not in env:
        return None
    raw = env.get("FLEET_EVAL_ROOT") or ""
    if not raw.strip():
        raise EvalRootRefused("FLEET_EVAL_ROOT is set but empty (step 2): refusing, an empty "
                              "path would resolve to the cwd")
    root = Path(raw).expanduser()
    if not root.is_dir():
        raise EvalRootRefused(f"FLEET_EVAL_ROOT {raw!r} is not an existing directory (step 2)")
    if os.stat(root).st_uid != os.getuid():
        raise EvalRootRefused(f"FLEET_EVAL_ROOT {raw!r} is not owned by this user (step 2)")
    root = root.resolve()
    ph = Path(passwd_home) if passwd_home is not None else globals()["passwd_home"]()
    ct = Path(code_tree) if code_tree is not None else globals()["code_tree"]()
    checks = [("3a", ph / ".steadfaste-fleet"), ("3b", ph / ".hermes"),
              ("3c", ph / "steadfaste-fleet")]
    for var in ("FLEET_DEPLOY_HOME", "FLEET_EVAL_REFUSE_DEPLOY_HOME"):
        val = (env.get(var) or "").strip()
        if val:
            checks.append(("3d", Path(val).expanduser()))
    checks.append(("3e", ct))
    repo = (env.get("FLEET_SESSION_REPO") or "").strip()
    if repo:
        checks.append(("3f", Path(repo).expanduser()))
    for step, loc in checks:
        if _overlaps(root, loc.resolve()):
            raise EvalRootRefused(f"FLEET_EVAL_ROOT {str(root)!r} overlaps {str(loc)!r} "
                                  f"(step {step}): eval state must never touch it")
    return root


def state_root(env=None) -> Path:
    """Where governance STATE lives: the eval root in eval mode, else
    ~/.steadfaste-fleet (today's location, unchanged)."""
    root = eval_root(env)
    return root if root is not None else Path.home() / ".steadfaste-fleet"


def log_root(env=None) -> Path:
    """Where the rotating log dir lives (``<log_root>/logs``). Eval mode: the eval
    root, ignoring FLEET_DEPLOY_HOME. Otherwise today's rule: FLEET_DEPLOY_HOME,
    else ~/.steadfaste-fleet."""
    env = os.environ if env is None else env
    root = eval_root(env)
    if root is not None:
        return root
    return Path(env.get("FLEET_DEPLOY_HOME") or (Path.home() / ".steadfaste-fleet"))
