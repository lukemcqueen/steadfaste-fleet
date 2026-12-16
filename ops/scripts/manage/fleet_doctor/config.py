"""
Config — paths, constants, and dynamic registries for fleet-doctor.

All path resolution, external service definitions, footprint manifests,
and source-parsing logic lives here.
"""

import os
import re
import sys
from pathlib import Path

# Ensure ops/scripts (parent-of-parent) is importable so fleet_lib resolves
# regardless of CWD or how this package was imported (mirrors fleet-doctor.py's
# bootstrap; required by the doctor's hermetic tests that import fleet_doctor).
_scripts_dir = Path(__file__).resolve().parents[2]
if str(_scripts_dir) not in sys.path:
    sys.path.insert(0, str(_scripts_dir))
from fleet_lib.env import get as fleet_env_get

# ── Base paths ──────────────────────────────────────────────────
HOME = Path.home()
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform == "linux"
HERMES_HOME = Path(os.environ.get("HERMES_HOME", HOME / ".hermes"))
FLEET_DEPLOY_HOME = Path(os.environ.get("FLEET_DEPLOY_HOME") or HOME / ".steadfaste-fleet")
JOBS_FILE = HERMES_HOME / "cron" / "jobs.json"
FLEET_ENV = HOME / "steadfaste-fleet" / ".env"
LEGACY_MODELS_ENV = HERMES_HOME / "models.env"
CONFIG_FILE = HERMES_HOME / "config.yaml"

# ── fleet repo discovery ───────────────────────────────────────
# NEVER the current directory: Path("") is ".", so the old discovery adopted ANY
# repo with an AGENTS.md the doctor happened to run in, and then failed checks
# for fleet files that do not exist there. The source dir comes from the ONE
# resolver (paths.inc.sh fleet_resolve_source_dir, `doctor` mode: $FLEET_REPO →
# the persisted state/source-dir that `fleet install` and every fleet-update.sh
# write run record → the script-relative walk-up (skipped inside the deploy dir)
# → ~/steadfaste-fleet → ~/git/steadfaste-fleet), then the doctor's legacy
# default ~/src/steadfaste-fleet. A candidate counts only when it IS a fleet
# repo (AGENTS.md, ops/scripts/fleet-update.sh and mcp-servers/). When none
# does, FLEET_REPO_FOUND is False and the checks that need the repo SKIP with the
# fix `fleet install` (cli.py) instead of failing against an unrelated directory.

def paths_inc():
  """paths.inc.sh — repo layout (ops/scripts/install), deployed (scripts/install)."""
  here = Path(__file__).resolve().parent
  for c in (here.parents[1] / "install" / "paths.inc.sh",
            here.parent / "install" / "paths.inc.sh",
            FLEET_DEPLOY_HOME / "scripts" / "install" / "paths.inc.sh"):
    if c.is_file():
      return c
  return None


def is_fleet_repo(p) -> bool:
  p = Path(p)
  return (p.is_absolute() and (p / "AGENTS.md").is_file()
          and (p / "ops" / "scripts" / "fleet-update.sh").is_file()
          and (p / "mcp-servers").is_dir())


def resolve_fleet_repo():
  """→ (Path | None, why). Never the current directory."""
  import subprocess
  notes = []
  inc = paths_inc()
  if inc is not None:
    try:
      r = subprocess.run(["bash", str(inc), "resolve", "doctor"], capture_output=True,
                         text=True, timeout=30, stdin=subprocess.DEVNULL)
      out = (r.stdout or "").strip()
      if r.returncode == 0 and out:
        cand = Path(out.splitlines()[-1])
        if is_fleet_repo(cand):
          return cand.resolve(), f"resolved {cand}"
        notes.append(f"{cand} is not a fleet repo")
      elif r.returncode == 3:
        parts = out.split("\t")
        notes.append(f"{parts[1] if len(parts) > 2 else 'record'} "
                     f"{parts[2] if len(parts) > 2 else out} is not a steadfaste-fleet clone")
    except (OSError, subprocess.TimeoutExpired) as e:
      notes.append(f"resolver failed: {e}")
  else:
    notes.append("paths.inc.sh not found")
  for cand in (HOME / "steadfaste-fleet", HOME / "src" / "steadfaste-fleet"):
    if is_fleet_repo(cand):
      return cand.resolve(), f"default clone {cand}"
  return None, "; ".join(notes) or "no steadfaste-fleet clone found"


_repo, FLEET_REPO_WHY = resolve_fleet_repo()
FLEET_REPO_FOUND = _repo is not None
# Not found: a path that cannot exist, so a repo-bound check that still ran would
# never read an unrelated tree. cli.py SKIPs those checks before they run.
FLEET_REPO = _repo if _repo is not None else FLEET_DEPLOY_HOME / "state" / "no-source-clone"

SCRIPTS_SRC = FLEET_REPO / "ops" / "scripts"
INSTALL_CRONS = SCRIPTS_SRC / "install-crons.sh"
FLEET_UPDATE = SCRIPTS_SRC / "fleet-update.sh"
INSTALL_ORCH_CRONS = SCRIPTS_SRC / "install" / "install-orch-crons.sh"
INSTALL_DREAM_CRONS = SCRIPTS_SRC / "install" / "install-dream-crons.sh"
# Marker created by install-dream-crons.sh when the optional dream layer is
# installed; removed on --uninstall. The doctor only EXPECTS dream crons when
# this marker exists — optional layer, conditional expectation (Luke 2026-08-06).
DREAM_LAYER_MARKER = FLEET_DEPLOY_HOME / "state" / "dream-layer-installed"
INSTALL_SCRIPT = FLEET_REPO / "ops" / "install" / "install.sh"
INSTALL_OLLAMA = SCRIPTS_SRC / "install" / "install-ollama.sh"
INSTALL_SCORE_HOOK = SCRIPTS_SRC / "install" / "install-score-hook.sh"
SYMLINK_AUDIT = SCRIPTS_SRC / "manage" / "symlink-audit.sh"
MCP_SERVERS_DIR = FLEET_REPO / "mcp-servers"

# ── Passthrough ─────────────────────────────────────────────────
CURL = os.environ.get("CURL_BIN", "curl")

# ── Agent role detection ─────────────────────────────────────────
# HOST-DERIVED ONLY — the fleet authority. The env vars AGENT_TYPE /
# IS_ORCHESTRATOR grant NO orchestrator powers (they are spoofable); the old
# env-first chain here could widen this doctor's task probe to fleet scope on a
# worker host whenever those vars were set. The rule lives once in
# fleet_lib.identity (see its docstring); this is one of its call sites.
from fleet_lib import identity as _identity

AGENT_ROLE = _identity.agent_role()

# ── External base URL resolution ────────────────────────────────
def resolve_external_base() -> str:
    """Determine the external base URL for service health checks."""
    base = fleet_env_get("DOCTOR_BASE") or ""
    if base:
        return base.rstrip("/")

    # Also check .env file (sourced by fleet-update.sh but not always in env)
    _env_file = Path.home() / "steadfaste-fleet" / ".env"
    try:
        for _line in _env_file.read_text().splitlines():
            _line = _line.strip()
            if _line.startswith("FLEET_DOCTOR_BASE="):
                _val = _line.split("=", 1)[1].strip().strip('"').strip("'")
                if _val:
                    return _val.rstrip("/")
    except (FileNotFoundError, OSError):
        pass  # expected — silently handled

    for env_key in ("FLEET_BUS_URL", "FLEET_BUS_FALLBACK_URL"):
        url = os.environ.get(env_key, "")
        if url:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            if parsed.scheme and parsed.hostname:
                return f"{parsed.scheme}://{parsed.hostname}"

    bus_conf = Path.home() / "steadfaste-fleet" / ".env"
    if bus_conf.exists():
        try:
            for line in bus_conf.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = (x.strip().strip("'\"").strip() for x in line.split("=", 1))
                v = re.sub(r"\s+#.*$", "", v).strip()
                if k in ("FLEET_BUS_URL", "FLEET_BUS_FALLBACK_URL") and v:
                    from urllib.parse import urlparse
                    parsed = urlparse(v)
                    if parsed.scheme and parsed.hostname:
                        return f"{parsed.scheme}://{parsed.hostname}"
        except OSError:
            print("expected — silently handled", file=sys.stderr)


EXTERNAL_BASE = resolve_external_base()

# ── Port prefix ─────────────────────────────────────────────────
_PORT_PREFIX_ENV = Path.home() / "steadfaste-fleet" / ".env"
_PORT_PREFIX = "13"
try:
    for _line in _PORT_PREFIX_ENV.read_text().split("\n"):
        _line = _line.strip()
        if _line.startswith("FLEET_NGINX_PORT_PREFIX="):
            _val = _line.split("=", 1)[1].strip().strip('"').strip("'")
            if _val:
                _PORT_PREFIX = _val
except (FileNotFoundError, OSError, IndexError):
    pass  # expected — silently handled
EXPECTED_MCP_SERVERS = {
    # "agent-bus" is the key the fleet actually REGISTERS (pi's install-pi-mcp.sh and this
    # host's config.yaml both use it). It was listed here as "fleet-bus" — which happens to
    # appear in the args PATH (fleet-bus-mcp.py), so the name-in-config check passed for the
    # wrong reason and `--fix` would have added a SECOND, wrongly-named server for the same
    # script. 2026-10-13.
    "agent-bus": "fleet-bus-mcp.py",
    # Two role-distinct registrations of the single loop-gov binary (Moses plan,
    # pro-reviewed 2026-10-29; Slice B): `review` (7 no-lock-authority tools,
    # --role review) and `loop-governance` (lock lifecycle + scoring + task
    # state, --role loop-governance). The doctor enforces BOTH present.
    "loop-governance": "loop-gov-mcp.py",
    "review": "loop-gov-mcp.py",
    "tasks": "task-mcp.py",
    "executor": "executor-mcp.py",
    # The memory/session surface itself (the fleet-context MCP server), declared in
    # ops/scripts/install/mcp-surface.inc.sh — the ONE definition of the fleet MCP
    # surface — but absent from this map until 2026-11-17, so the doctor never
    # reported a host where it was unwired. It is NOT orchestrator-only:
    # install-pi-mcp.sh and audit-pi-integration.sh both REQUIRE it on every host.
    "fleet-context": "fleet-context-mcp.py",
}

# No MCP server is orchestrator-only (operator decision 2026-12-09, cycle 12357: every
# coding agent gets the same surface on every host, mcp-surface.inc.sh). The R0.7 data
# boundary is enforced inside executor-mcp.py, not by withholding the server.

# ── External services ───────────────────────────────────────────
EXTERNAL_SERVICES = [
    ("Dashboard", f"{EXTERNAL_BASE}:{_PORT_PREFIX}001/", "401"),
    ("Langfuse", f"{EXTERNAL_BASE}:{_PORT_PREFIX}002/", "401"),
    ("Agent Bus", f"{EXTERNAL_BASE}:{_PORT_PREFIX}004/health", "401"),
]

# ── Core install footprint ──────────────────────────────────────
CORE_FOOTPRINT = [
    (".hermes", "d", "Hermes config directory"),
    (".hermes/cron", "d", "Cron jobs directory"),
    (".hermes/skills", "d", "Skills directory"),
    (".hermes/config.yaml", "f", "Hermes configuration"),
    (".steadfaste-fleet", "d", "Cortex home directory"),
    (".steadfaste-fleet/scripts", "d", "Deployed scripts"),
    (".steadfaste-fleet/sessions", "d", "Session archive"),
    (".steadfaste-fleet/hooks", "d", "Shared hooks directory"),
    (".steadfaste-fleet/state", "d", "State directory"),
    (".steadfaste-fleet/memory", "d", "Agent memory directory"),
    (".local/bin/hermes", "f", "Hermes CLI binary"),
    ("brain", "d", "Knowledge brain root"),
    ("brain/lessons", "d", "Lessons directory"),
]

# ── Bus alert config paths ──────────────────────────────────────
REPO_OWNERS_PATH = FLEET_DEPLOY_HOME / "config" / "repo-owners.yaml"
REPO_OWNERS_TEMPLATE = FLEET_REPO / "docs" / "templates" / "repo-owners.yaml"
BUS_CONFIG_PATHS = [
    HOME / "steadfaste-fleet" / ".env",
]


# ── Dynamic registries (parsed from source) ─────────────────────

def parse_expected_crons():
    """Read expected cron names from install-crons.sh's create_cron calls,
    conditionally including orchestrator-only crons based on AGENT_ROLE.

    The source of truth for 'which crons should exist' is the set of create_cron calls,
    NOT the uninstall array (which tracks names for cleanup purposes, including legacy
    crons that no longer have create_cron entries).

    Agent role logic:
    - orchestrator: universal crons + orch crons (full fleet set)
    - server / dev: universal crons only (orch crons excluded)
    """
    text = _read_file(INSTALL_CRONS)
    if not text:
        return []
    names = re.findall(r'^create_cron\s+"([^"]+)"', text, re.MULTILINE)
    orch_crons = set(parse_orch_crons())
    dream_crons = parse_dream_crons()  # [] when layer not installed

    if AGENT_ROLE == "orchestrator":
        # Orchestrator expects ALL crons: universal (from install-crons.sh) + orch crons
        result = [n for n in names if n != "system-heartbeat"]
        result.extend(sorted(orch_crons))
        result.extend(sorted(dream_crons))
        return result
    else:
        # Server / dev: universal crons only, exclude any that are orch-only
        result = [n for n in names if n != "system-heartbeat" and n not in orch_crons]
        result.extend(sorted(dream_crons))
        return result


def parse_dream_crons():
    """Read optional dream-layer cron names from install-dream-crons.sh.

    Conditional expectation: dream crons are EXPECTED only when the layer is
    installed (marker file present). Agents that never ran
    install-dream-crons.sh have no marker → no dream crons expected → no
    false doctor FAIL. Agents that installed the layer get full validation
    (missing dream cron = FAIL, matching universal-cron behaviour).

    Source = create_cron calls (same convention as the other parsers).
    """
    if not DREAM_LAYER_MARKER.exists():
        return []
    text = _read_file(INSTALL_DREAM_CRONS)
    if not text:
        return []
    return re.findall(r'^create_cron\s+"([^"]+)"', text, re.MULTILINE)


def parse_orch_crons():
    """Read orchestrator-only cron names from install-orch-crons.sh.

    Source = create_cron calls, NOT the uninstall array. The uninstall array
    (``for job in \\`` block) tracks names for cleanup — including legacy
    crons with no create_cron entry — so it must never be used as the
    expected-cron source. (Found 2026-08-03: fleet-bus-failover-watchdog was
    registered in BOTH install-crons.sh (universal) and the orch uninstall
    array, so workers — who exclude 'orch crons' — never saw it as expected
    and the doctor flagged it orphan/extra on every worker host.)
    """
    text = _read_file(INSTALL_ORCH_CRONS)
    if not text:
        return []
    return re.findall(r'^create_cron\s+"([^"]+)"', text, re.MULTILINE)


def _reads_env_var(text, var):
    """True when a script READS the variable rather than merely naming it.

    A docstring or comment that names a variable is documentation, not a consumer: counting those
    certified CREATIVE_MODEL — documented as "reserved ... (no default yet)" and read by nothing
    — as consumed (measured 2026-10-14). The forms that read it:
      get_model("VAR", …) · os.environ.get("VAR") · os.environ["VAR"] · getenv("VAR") · $VAR
    """
    patterns = (
        rf'get_model\(\s*["\']{var}["\']',
        rf'os\.environ\.get\(\s*["\']{var}["\']',
        rf'os\.environ\[\s*["\']{var}["\']',
        rf'getenv\(\s*["\']{var}["\']',
        rf'\$\{{{var}\b',
        rf'\${var}\b',
    )
    return any(re.search(p, text) for p in patterns)


def find_script_consumers(roots=None):
    """Scan the repo's script-bearing trees for .env variable names.

    RECURSIVE, and over every tree a consumer can live in. The previous version iterated
    `FLEET_REPO/ops/scripts` NON-recursively, while the real consumers sit in
    `ops/scripts/manage/`, `ops/offline/`, `ops/web-cache/` and `mcp-servers/` — so the doctor
    reported three HEALTHY model variables (JUDGE_MODEL, EMBEDDING_MODEL, CODING_MODEL) as
    "defined but zero consumer scripts reference it" (measured 2026-10-14). A check that cannot
    see its input reports the input as missing.

    Compiled caches and test files are not consumers: a `__pycache__` entry is a copy of a file
    already counted, and a test that mentions a variable name does not READ it.
    """
    if roots is None:
        roots = [FLEET_REPO / "ops", FLEET_REPO / "core", FLEET_REPO / "mcp-servers"]
    known_vars = ["JUDGE_MODEL", "EMBEDDING_MODEL", "CODING_MODEL", "CREATIVE_MODEL"]
    consumers = {v: [] for v in known_vars}
    skip_dirs = {"__pycache__", ".git", "node_modules", "docs", "evidence", "fixtures",
                 "fleet_doctor"}
    for root in roots:
        try:
            root = Path(root)
        except TypeError:
            # A caller that hands in a non-path entry gets it skipped, not a traceback: a check
            # must not crash on malformed input (found by the boundary probe).
            continue
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            if any(part in skip_dirs for part in path.parts):
                continue
            if path.name.startswith("test_") or path.suffix not in (".py", ".sh"):
                continue
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            for var in known_vars:
                if path.name not in consumers[var] and _reads_env_var(text, var):
                    consumers[var].append(path.name)
    return consumers


def _read_file(path):
    """Internal helper — read file content, return empty string on error."""
    try:
        return Path(path).read_text()
    except (FileNotFoundError, OSError):
        return ""
