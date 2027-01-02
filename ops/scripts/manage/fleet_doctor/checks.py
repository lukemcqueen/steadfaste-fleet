"""
Checks — all health check functions for fleet-doctor.

Each check_* function accepts a Results object and appends results.
"""

import ast
import hashlib
import json
import shutil
import logging
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import concurrent.futures

from .immutability import immutable_remediation, is_file_immutable
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ── Pin the STDLIB `queue` BEFORE the sys.path insert below ──────────────────
# The insert below adds `parents[2]`, which on a deployed host IS the deploy
# root (~/.steadfaste-fleet) — and the deploy places the bus's queue.py there
# (`register "core/fleet_bus/queue.py" "${FLEET_DEPLOY_HOME}/queue.py"`,
# load-bearing: the deployed gateway expects it). With that directory ahead of
# the stdlib, `import queue` resolves to the bus module and every
# concurrent.futures.ThreadPoolExecutor dies with
#   AttributeError: module 'queue' has no attribute 'SimpleQueue'
# (check_harness_registry, DEPLOYED path only — the in-repo tree has no
# top-level queue.py, which is exactly why it never reproduced from the repo
# root). Load the stdlib module explicitly and pin it in sys.modules so the
# shadow is inert no matter where sys.path later points.
def _pin_stdlib_queue() -> None:
    import importlib.util
    import sysconfig
    current = sys.modules.get("queue")
    if current is not None and hasattr(current, "SimpleQueue"):
        return
    std = Path(sysconfig.get_paths()["stdlib"]) / "queue.py"
    spec = importlib.util.spec_from_file_location("queue", str(std))
    if spec is None or spec.loader is None:
        # Fail closed and loudly: silently continuing would leave the shadow in
        # place and break ThreadPoolExecutor later, far from the cause.
        raise ImportError(f"cannot load the stdlib queue module from {std}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["queue"] = module


_pin_stdlib_queue()

# Ensure ops/scripts (parent-of-parent) is importable so fleet_lib resolves
# regardless of CWD or import context (mirrors fleet-doctor.py's bootstrap).
_scripts_dir = Path(__file__).resolve().parents[2]
if str(_scripts_dir) not in sys.path:
    sys.path.insert(0, str(_scripts_dir))
from fleet_lib.context_budget import COMPACT_AT_TOKENS as _USAGE_COMPACT_WINDOW
from fleet_lib.env import get as fleet_env_get

from .router_layer import config_model_state

log = logging.getLogger(__name__)

from .config import (
  HOME,
  IS_MAC,
  IS_LINUX,
  FLEET_REPO,
  FLEET_DEPLOY_HOME,
  HERMES_HOME,
  JOBS_FILE,
  FLEET_ENV,
  LEGACY_MODELS_ENV,
  CONFIG_FILE,
  INSTALL_CRONS,
  INSTALL_ORCH_CRONS,
  INSTALL_SCRIPT,
  INSTALL_OLLAMA,
  SYMLINK_AUDIT,
  MCP_SERVERS_DIR,
  CURL,
  EXPECTED_MCP_SERVERS,
  EXTERNAL_SERVICES,
  CORE_FOOTPRINT,
  AGENT_ROLE,
  parse_expected_crons,
  parse_orch_crons,
  find_script_consumers,
)
from .helpers import run, run_bg, http_get, read_file, bus_server_running, find_similar_name
from .results import Results

# Provenance tag the orphan-cycle reaper writes into unscored_reason. MUST match
# loop-gov-mcp.py ORPHAN_REAPER_TAG — a test asserts the two agree, so the check
# that corroborates a reaper's close can never drift from the writer.
ORPHAN_REAPER_TAG = "[orphan-reaper]"


# The ONE canonical fleet env (gitignored). Module-level so tests can
# redirect it: monkeypatch.setattr(checks, "FLEET_ENV_FILE", tmp_path / ".env").
FLEET_ENV_FILE = Path.home() / "steadfaste-fleet" / ".env"


def _read_config_from_bus_conf(key: str) -> str:
  """Read a value from .env by key. Returns '' if not found."""
  conf_path = FLEET_ENV_FILE
  if not conf_path.exists():
    return ""
  try:
    for line in conf_path.read_text().splitlines():
      if line.startswith(f"{key}="):
        val = line.split("=", 1)[1].strip().strip("\"'")
        return val
  except OSError:
    log.warning("Could not read bus config file: %s", conf_path)
  return ""


_CODE_SUFFIXES = (".py", ".sh")
# The deployer script IS the register map — it is never registered in itself.
_NOT_DEPLOYED = {"ops/scripts/fleet-update.sh"}


def _missing_imports_in_deployed_packages(dmap: dict) -> list:
  """Deployed modules that import a sibling module the deploy tree does not have.

  The deployer copies ONLY what register() names. A module added to a deployed
  package but never registered is therefore never copied, and the deployed program
  crashes on import — while HEAD equals the deployed revision, so a revision
  comparison cannot see it. Measured 2026-11-24: fleet_doctor/env_backup_sprawl.py
  shipped in the repo but not in the deploy tree, and "Deploy sync" reported PASS
  while the deployed doctor died on ModuleNotFoundError.

  Detection is by IMPORT, not by directory listing: a shared directory like
  ops/scripts/ deploys only some of its files by design, so "unregistered file in a
  deployed dir" would flag dozens of legitimate helpers. An import that cannot be
  resolved in the deploy tree is the defect that actually crashes.
  """
  missing: list = []
  seen: set = set()
  for src, dest in dmap.items():
    if not str(src).endswith(".py"):
      continue
    dest_dir = Path(dest).parent
    if dest_dir in seen or not dest_dir.is_dir():
      continue
    seen.add(dest_dir)
    for py in sorted(dest_dir.glob("*.py")):
      try:
        tree = ast.parse(py.read_text(errors="replace"))
      except (OSError, SyntaxError):
        continue
      for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.ImportFrom) and node.level >= 1:
          if node.module:
            names = [node.module.split(".")[0]]
          else:
            names = [a.name for a in node.names]
        for name in names:
          if not name or name == "*":
            continue
          if not (dest_dir / f"{name}.py").exists() and not (dest_dir / name).is_dir():
            missing.append(f"{py.name} imports {name} (not deployed)")
  return sorted(set(missing))


def _deploy_map() -> dict:
  """repo-relative source path -> deployed absolute path, parsed from fleet-update.sh.

  The register()/register_orch() map is the ONE definition of what a deploy
  covers; nothing derives it, so the doctor reads it from the same file the
  deployer does (mirrors check_stale_deploys' parse — orch entries are skipped on
  a non-orchestrator host because they do not deploy there).
  """
  out: dict = {}
  cortex_update = FLEET_REPO / "ops" / "scripts" / "fleet-update.sh"
  if not cortex_update.exists():
    return out
  for line in cortex_update.read_text(errors="replace").splitlines():
    s = line.strip()
    if s.startswith("#") or not (s.startswith("register ") or s.startswith("register_orch ")):
      continue
    m = re.match(r'register(?:_orch)?\s+"([^"]+)"\s+"([^"]+)"', s)
    if not m:
      continue
    if s.startswith("register_orch ") and AGENT_ROLE != "orchestrator":
      continue
    dest = (m.group(2).replace("${FLEET_DEPLOY_HOME}", str(FLEET_DEPLOY_HOME))
                      .replace("${HOME}", str(Path.home())))
    out[m.group(1)] = Path(dest)
  return out


def _stripped_md5(data: bytes) -> str:
  """MD5 of file content with the cortex SOURCE banner stripped.

  The deployer inserts a banner (shebang + 2 header lines + blank), so a RAW
  comparison of a deployed script against its repo source always differs; the
  banner is not content. Same strip as the hooks-drift check.

  Trailing newlines are normalized: one side of this comparison comes from a
  helper that strips its captured output, so without this a file could read as
  "not deployed" purely because of a final newline (found by the hermetic test
  the first time it ran, not by inspection).
  """
  import hashlib as _hl
  text = data.decode("utf-8", errors="surrogateescape")
  lines = text.splitlines(keepends=True)
  if (len(lines) >= 4 and lines[0].startswith("#!")
      and lines[1].startswith("# SOURCE:") and "Do NOT edit" in lines[2]):
    text = "".join([lines[0]] + lines[4:])
  elif len(lines) >= 3 and lines[0].startswith("# SOURCE:") and "Do NOT edit" in lines[1]:
    text = "".join(lines[3:])
  return _hl.md5(text.rstrip("\n").encode("utf-8", errors="surrogateescape")).hexdigest()


def check_repo(res: "Results") -> None:
  """1. Repo integrity: on main, clean, up to date."""
  if not FLEET_REPO.is_dir():
    res.add(
      "Repo exists", "FAIL", f"Not found at {FLEET_REPO}",
      "Set FLEET_REPO env var or clone to ~/steadfaste-fleet",
    )
    return
  if not (FLEET_REPO / ".git").is_dir():
    res.add("Repo git", "FAIL", "Not a git repository", "Run: git init or git clone")
    return

  branch = run_bg(["git", "-C", str(FLEET_REPO), "rev-parse", "--abbrev-ref", "HEAD"])
  if branch == "main":
    res.add("Repo branch", "PASS", f"on '{branch}'")
  else:
    res.add("Repo branch", "WARN", f"on '{branch}' not 'main'", "Run: git checkout main")

  status = run_bg(["git", "-C", str(FLEET_REPO), "status", "--porcelain"])
  if not status:
    res.add("Repo clean", "PASS")
  else:
    lines = status.count("\n") + 1
    res.add("Repo clean", "WARN", f"{lines} uncommitted change(s)", "Run: git status to review")

  run(["git", "-C", str(FLEET_REPO), "fetch", "origin", "--quiet"], timeout=15)
  behind = run_bg(["git", "-C", str(FLEET_REPO), "rev-list", "--count", "HEAD..origin/main"])
  if behind and behind != "0":
    res.add("Repo sync", "WARN", f"{behind} commit(s) behind origin/main", "REQUIRED: git pull --rebase")
  else:
    res.add("Repo sync", "PASS", "up to date with origin/main")

  # ── Deploy sync: is git HEAD deployed to runtime? ──
  # CONTENT-scoped (2026-10-09): when HEAD is ahead of the deployed revision, ask
  # which DEPLOY-MAP files changed in that range and compare each against its
  # deployed copy — instead of failing on the revision alone. On a host where
  # several sessions share one checkout, a peer's commit that touches only
  # non-deployed paths (docs, evidence, tests) used to FAIL this check and block
  # an unrelated session's push; measured three times on esther in one session.
  # Fail-closed is UNCHANGED: a deploy-map file whose deployed copy differs (or is
  # missing) still FAILs, and the failing files are NAMED. A revision that cannot
  # be resolved is reported as could-not-verify, never as a pass.
  update_commit_file = FLEET_DEPLOY_HOME / "state" / "update-commit"
  if update_commit_file.exists():
    deployed_commit = update_commit_file.read_text().strip()
    head_commit = run_bg(["git", "-C", str(FLEET_REPO), "rev-parse", "HEAD"])
    dmap = _deploy_map()
    # A revision comparison cannot see a module the register map never names: the
    # deployer never copies it, so HEAD can equal the deployed revision while the
    # deployed package is missing an importable file. Check the deployed modules'
    # own imports instead.
    unregistered = _missing_imports_in_deployed_packages(dmap)
    if deployed_commit and head_commit and deployed_commit != head_commit:
      resolvable = run_bg(["git", "-C", str(FLEET_REPO), "rev-parse", "--verify", "--quiet",
                           deployed_commit + "^{commit}"])
      if not resolvable:
        res.add("Deploy sync", "WARN",
            f"deployed revision {deployed_commit[:12]} does not resolve in this repo — "
            f"could not verify what changed since it",
            "Run: fleet-update.sh")
      else:
        changed = run_bg(["git", "-C", str(FLEET_REPO), "diff", "--name-only",
                          f"{deployed_commit}..HEAD"]) or ""
        # Seed with the unregistered sweep: a file the map never names cannot be
        # caught by the changed-file loop below (it skips unmapped paths).
        not_deployed = list(unregistered)
        checked = 0
        for rel in [ln.strip() for ln in changed.splitlines() if ln.strip()]:
          dest = dmap.get(rel)
          if dest is None:
            continue                      # not a deployed artifact (docs/evidence/tests)
          checked += 1
          src_text = run_bg(["git", "-C", str(FLEET_REPO), "show", f"HEAD:{rel}"])
          if not src_text:
            not_deployed.append(f"{rel} (unreadable at HEAD)")
            continue
          try:
            deployed_bytes = dest.read_bytes()
          except OSError:
            not_deployed.append(f"{rel} (deployed copy missing: {dest})")
            continue
          if _stripped_md5(deployed_bytes) != _stripped_md5(src_text.encode("utf-8", errors="surrogateescape")):
            not_deployed.append(rel)
        if not_deployed:
          shown = ", ".join(not_deployed[:5])
          if len(not_deployed) > 5:
            shown += f" (+{len(not_deployed) - 5} more)"
          res.add("Deploy sync", "FAIL",
              f"HEAD ({head_commit[:12]}) is ahead of the last deploy ({deployed_commit[:12]}) and "
              f"{len(not_deployed)} changed deploy-map file(s) are NOT deployed: {shown}",
              "REQUIRED: Run: fleet-update.sh ")
        else:
          res.add("Deploy sync", "PASS",
              f"content-current — every deploy-map file changed since the last deploy "
              f"({deployed_commit[:12]}) matches its deployed copy ({checked} checked)")
    elif unregistered:
      shown = ", ".join(unregistered[:5])
      if len(unregistered) > 5:
        shown += f" (+{len(unregistered) - 5} more)"
      res.add("Deploy sync", "FAIL",
          f"deployed revision matches HEAD, but {len(unregistered)} repo code file(s) in a "
          f"deployed directory are NOT in the deploy map and are missing from the deploy tree: {shown}",
          "REQUIRED: register the file(s) in ops/scripts/fleet-update.sh, then Run: fleet-update.sh")
    else:
      res.add("Deploy sync", "PASS", "deployed commit matches HEAD")
  else:
    res.add("Deploy sync", "WARN", "state/update-commit not found — deploy status unknown",
        "Run: fleet-update.sh (creates state/update-commit)")

  # Private repo migration check
  _private = HOME / "steadfaste-fleet-private"
  _agent_inbox = HOME / "agent-inbox-private"
  if _private.is_dir():
    if (_private / ".git").is_dir():
      res.add("Private repo", "WARN",
          "~/steadfaste-fleet-private still has .git — migrate to ~/private-data/",
          "mv ~/steadfaste-fleet-private ~/private-data && rm -rf ~/private-data/.git")
    else:
      res.add("Private repo", "INFO", "~/steadfaste-fleet-private migrated (no .git)")
  if _agent_inbox.is_dir():
    res.add("Private repo", "WARN",
        "~/agent-inbox-private still exists — file-based inbox is dead",
        "rm -rf ~/agent-inbox-private")


def check_deployed_gate_smoke(res: "Results") -> None:
  """1c. Deployed-gate smoke test: the deployed adversarial-verify.py must
  be able to resolve its lib module (toon_parse).

  2026-08-24 blunder: the deployed verifier resolved its lib path to a
  non-existent dir (dirname×2 from scripts/ — one level too shallow) and
  the except:pass silently swallowed the import error → the TOON gate was
  DEAD in production while checksums passed and repo-layout tests passed.
  This check executes the deployed verifier's lib resolution so that class
  of repo-works/deployed-broken can never ship silently again.
  """
  try:
    import json as _json
    import subprocess as _sp
    verifier = FLEET_DEPLOY_HOME / "scripts" / "adversarial-verify.py"
    if not verifier.exists():
      res.add("Deployed gate smoke", "INFO",
              "adversarial-verify.py not deployed — nothing to smoke-test")
      return
    # Run the deployed verifier against a malformed-TOON fixture; if the
    # lib path is broken, the TOON check silently no-ops → 0 findings.
    tmp_fixture = FLEET_DEPLOY_HOME / "state" / ".gate-smoke-toon.py"
    tmp_fixture.parent.mkdir(parents=True, exist_ok=True)
    tmp_fixture.write_text(
        "tasks[2]{id,title}:\n  T-1,a\n  T-2,b\n", encoding="utf-8")
    try:
      out = _sp.run(
          [sys.executable, str(verifier), "--file", str(tmp_fixture),
           "--level", "A2", "--json"],
          capture_output=True, text=True, timeout=30)
      if out.returncode != 0:
        res.add("Deployed gate smoke", "FAIL",
                f"deployed verifier exited {out.returncode}: {out.stderr[:120]}",
                "Run: fleet-update.sh then re-run doctor")
        return
      try:
        data = _json.loads(out.stdout)
      except _json.JSONDecodeError:
        res.add("Deployed gate smoke", "FAIL",
                "deployed verifier JSON output unparseable",
                "Check: python3 ~/.steadfaste-fleet/scripts/adversarial-verify.py --file X --level A2 --json")
        return
      patterns = [f.get("pattern") for f in data.get("findings", [])]
      if "malformed-toon" in patterns:
        res.add("Deployed gate smoke", "PASS",
                "deployed verifier TOON check active (malformed fixture flagged)")
      else:
        res.add("Deployed gate smoke", "FAIL",
                "deployed verifier did NOT flag malformed TOON — TOON check "
                "silently disabled (lib resolution broken?)",
                "Check ~/.steadfaste-fleet/scripts/lib/toon_parse.py exists; "
                "adversarial-verify.py lib path must resolve in deployed layout")
    finally:
      tmp_fixture.unlink(missing_ok=True)
  except Exception as _e:  # advisory — never crash the doctor
    res.add("Deployed gate smoke", "WARN",
            f"smoke test could not run: {type(_e).__name__}: {str(_e)[:120]}")


def check_adversarial_review(res: "Results") -> None:
  """Adversarial-review capability (M6) — event-driven hard gate.

  The reviewer fires in loop-gov-mcp.py `end_change` (complexity-gated), NOT a
  cron. This check verifies the CAPABILITY is intact so the hard gate can fire
  — a broken reviewer must not silently degrade governance:
    (a) the fixed prompt template is present AND carries the marker;
    (b) the MCP server's review helpers import cleanly (so end_change's gate
        cannot crash mid-close);
    (c) on orchestrator hosts the OpenRouter key is resolvable (else a complex
        close refuses with "reviewer unavailable" — fail loudly, correctly, but
        the operator must be able to see and fix it).
  """
  template = FLEET_DEPLOY_HOME / "templates" / "adversarial-reviewer-prompt.md"
  repo_template = FLEET_REPO / "docs" / "templates" / "adversarial-reviewer-prompt.md"

  # (a) Template present and carries the reviewer marker.
  t = template if template.exists() else repo_template
  if not t.exists():
    res.add("Self-adversarial review template", "FAIL",
            f"prompt template missing (checked {template} and {repo_template})",
            "Run: fleet-update.sh (registers docs/templates/adversarial-reviewer-prompt.md)")
  elif "=== REVIEWED MATERIAL ===" not in t.read_text(errors="replace"):
    res.add("Self-adversarial review template", "FAIL",
            "template is missing the === REVIEWED MATERIAL === marker",
            "Restore docs/templates/adversarial-reviewer-prompt.md from git, then fleet-update.sh")
  else:
    res.add("Self-adversarial review template", "PASS", "present with REVIEWED MATERIAL marker")

  # (b) The MCP server's review helpers import cleanly — end_change's gate must
  # not raise on a missing/renamed helper.
  # NOTE: this import probe must never kill the doctor. loop-gov-mcp.py
  # sys.exit(1)s at import when the probing interpreter lacks the `mcp`
  # package (Titus runs the doctor under /usr/local/bin/python3, 2026-09-28).
  # SystemExit derives from BaseException, so `except Exception` does NOT
  # catch it — the whole doctor died before printing its report. A missing
  # mcp SDK is an environment problem (the doctor's other checks still matter)
  # → WARN with the interpreter remedy; real import errors stay FAIL.
  try:
    import importlib.util as _ilu
    mcp = FLEET_DEPLOY_HOME / "tools" / "loop-governance" / "loop-gov-mcp.py"
    if not mcp.exists():
      mcp = FLEET_REPO / "mcp-servers" / "loop-gov-mcp.py"
    spec = _ilu.spec_from_file_location("loop_gov_doctor_probe", mcp)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    helpers = ["_adversarial_review_gate", "_complexity", "_extract_verdict",
               "_call_reviewer", "_review_template_text"]
    missing = [h for h in helpers if not hasattr(mod, h)]
    if missing:
      res.add("Self-adversarial review gate", "FAIL",
              f"loop-gov-mcp.py missing helpers: {', '.join(missing)}",
              "The end_change hard gate cannot run — restore the review section in mcp-servers/loop-gov-mcp.py")
    else:
      res.add("Self-adversarial review gate", "PASS",
              "end_change hard gate helpers present in loop-gov-mcp.py")
  except SystemExit as _se:
    res.add("Self-adversarial review gate", "WARN",
            f"loop-gov-mcp.py refused to import under {sys.executable} "
            f"(exit {_se.code}) — usually the 'mcp' package is missing from "
            "this interpreter; review helpers unverifiable here",
            "Run the doctor with the cortex venv python "
            "(~/.steadfaste-fleet/venv/bin/python3 ~/.steadfaste-fleet/scripts/fleet-doctor.py) "
            "so the MCP SDK imports and the gate can be verified")
  except Exception as _e:
    res.add("Self-adversarial review gate", "FAIL",
            f"loop-gov-mcp.py import failed: {type(_e).__name__}: {str(_e)[:160]}",
            "Fix the MCP server import — end_change would crash on a complex close")

  # (c) Orchestrator-only: the key must be resolvable or complex closes refuse.
  if AGENT_ROLE == "orchestrator":
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
      hermes_env = HERMES_HOME / ".env"
      try:
        if hermes_env.exists():
          for line in hermes_env.read_text().splitlines():
            if line.startswith("OPENROUTER_API_KEY="):
              key = line.split("=", 1)[1].strip().strip('"').strip("'")
              break
      except OSError:
        key = ""
    if key:
      res.add("Self-adversarial review key", "PASS", "OPENROUTER_API_KEY resolvable")
    else:
      res.add("Self-adversarial review key", "FAIL",
              "OPENROUTER_API_KEY not set (env or ~/.hermes/.env) — complex closes will refuse",
              "Set OPENROUTER_API_KEY in ~/.hermes/.env so the review hard gate can call the model")


def _daemon_start_epoch(pid: str) -> float | None:
    """Epoch at which a process started, via `ps -o lstart`. Cross-platform."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return None
    if not out:
        return None
    for fmt in ("%a %b %d %H:%M:%S %Y", "%a %b %e %H:%M:%S %Y"):
        try:
            return datetime.strptime(out, fmt).timestamp()
        except (ValueError, TypeError):
            continue
    return None


def _read_daemon_stamp() -> tuple:
    """The daemon stamp as a PER-PID MAP, migrating a legacy single-pid object.

    Returns ``(map, None)`` when the stamp reads clean, or ``({}, err)`` with the
    reason when it is missing, unparsable, or the wrong shape — so a corrupt or
    unreadable stamp is surfaced as an explicit COULD-NOT-VERIFY (never silently
    passed off as "no daemon wrote a stamp", which the caller could misread as a
    clean PASS).

    ``loop-gov-mcp.py`` writes ``{str(pid): {started, module, sha256}}``. A first
    generation wrote a single ``{pid, sha256}`` object, which the second of two
    session-spawned sibling daemons overwrote (measured 2026-11-15: pids
    2285405/2285456) — so the un-stamped sibling read "COULD NOT VERIFY" forever.
    Normalize either shape to the map so every daemon is content-verifiable.
    """
    try:
        data = json.loads((Path.home() / ".steadfaste-fleet" / "state"
                           / "loop-gov-daemon.json").read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {}, f"stamp file unreadable: {type(e).__name__}: {e}"
    if not isinstance(data, dict):
        return {}, f"stamp file has shape {type(data).__name__}, expected a JSON object"
    if "pid" in data and isinstance(data.get("sha256"), str):
        return {str(data["pid"]): data}, None     # legacy single-pid object -> map
    return data, None


def _owned_by_gateway(pid: str) -> bool | None:
    """True if a gateway process is an ancestor of `pid`; False if a Claude Code session is the
    nearest owner (it reloads the module at its next start); None if neither can be shown —
    including a process reparented to init/launchd, an orphan that no restart event reloads.
    Walks at most 8 parents via `ps -o` ppid=, args= and comm=. `comm` is needed because the
    Claude desktop app's program path contains a space ("Application Support"), so the first
    whitespace-separated word of `args` is only part of it."""
    cur = str(pid)
    for _ in range(8):
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", cur], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            return None
        if not out.isdigit() or out in ("0", "1"):
            return None
        try:
            args = subprocess.run(["ps", "-o", "args=", "-p", out], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
            comm = subprocess.run(["ps", "-o", "comm=", "-p", out], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            return None
        if not args:
            return None
        if any(m in args for m in _GATEWAY_ARGV_MARKERS):
            return True
        if "claude" in (os.path.basename(args.split()[0]), os.path.basename(comm)):
            return False
        cur = out
    return None


def check_stale_loop_gov_daemon(res: "Results") -> None:
    """Warn when the running loop-governance MCP daemon serves a STALE module.

    The daemon loads loop-gov-mcp.py ONCE at startup and keeps running that code
    until a real restart — so a deploy that replaces the module (fleet-update
    registers mcp-servers/loop-gov-mcp.py -> ~/.steadfaste-fleet/tools/...) leaves the
    daemon serving the OLD logic from the file that is now newer on disk. Measured
    symptom (Titus/pi, 2026-10-14, recurring): feedback_accept writes MOVE_ON and
    reports success, but the first end_change() still reads the cycle as PENDING —
    a `cycle_query` round-trip (a fresh DB read) happens to make a retry succeed, so
    every close needs a declaration + a retry + an investigation.

    Signal: process start time vs the mtime of the module file that process actually
    loads (parsed from its argv). If the file changed after the daemon started, the
    daemon cannot be running the current code. Fix is an operator restart, so this is
    a WARN (nothing is broken, the new code simply is not loaded yet) — the same shape
    as the restart-pending marker, applied to the loop-gov daemon instead of the
    Hermes scheduler.
    """
    try:
        ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True,
                            text=True, timeout=10).stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        res.add("loop-gov daemon", "SKIP",
                f"could not scan processes: {type(e).__name__}")
        return
    daemons = []
    for line in ps.splitlines():
        if "loop-gov-mcp.py" not in line:
            continue
        stripped = line.strip()
        if stripped.startswith(("grep", "PID")):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid, args = parts[0], parts[1]
        # The module that process LOADS is the .py path in its argv.
        mod_path = None
        for tok in args.split():
            if not tok.endswith("loop-gov-mcp.py"):
                continue
            try:
                # Another user's daemon can name a module this user may not
                # stat (PermissionError): nothing to compare, never a crash.
                readable = Path(tok).is_file()
            except OSError:
                readable = False
            if readable:
                mod_path = Path(tok)
                break
        if mod_path is None:
            continue
        try:
            mod_mtime = mod_path.stat().st_mtime
        except OSError:
            continue
        try:
            mod_sha = hashlib.sha256(mod_path.read_bytes()).hexdigest()
        except OSError:
            mod_sha = None
        start = _daemon_start_epoch(pid)
        if start is None:
            continue
        daemons.append((pid, mod_path, start, mod_mtime, mod_sha))
    if not daemons:
        # No daemon running is a different problem the MCP-server check handles.
        res.add("loop-gov daemon", "SKIP",
                "no running loop-gov-mcp.py daemon found to compare")
        return
    # CONTENT FIRST. The daemon records the sha256 of the file it LOADED (see _write_daemon_stamp
    # in loop-gov-mcp.py), so staleness is a content question. mtime cannot answer it: measured
    # 2026-10-18, a deploy advanced the deployed module's mtime while its body stayed byte-identical
    # to the repo source, and this check called a CURRENT daemon stale — a warning that fired on
    # every deploy and could only be "fixed" by a restart that changed nothing.
    stamp, stamp_err = _read_daemon_stamp()
    if stamp_err:
        # A corrupt/unreadable stamp hides which code each daemon LOADED. Surface it
        # as an explicit WARN (rather than silently degrading to {} and falling back
        # to a timestamp judgement that can even read as PASS for a stale daemon).
        res.add("loop-gov daemon", "WARN",
                f"COULD NOT VERIFY — {stamp_err}",
                "A corrupt/unreadable daemon stamp hides which code each daemon loaded. "
                "Repair the file (or delete it so the next daemon writes it fresh and "
                "atomically); until then staleness cannot be content-checked.")
        return
    stale, unverified = [], []
    for pid, mod_path, start, mod_mtime, mod_sha in daemons:
        rec = stamp.get(str(pid)) if isinstance(stamp, dict) else None
        rec_sha = rec.get("sha256") if isinstance(rec, dict) else None
        if rec_sha and mod_sha:
            if rec_sha != mod_sha:
                stale.append((pid, f"pid {pid} loaded {rec_sha[:12]}, the file is now {mod_sha[:12]}"))
            continue
        if mod_mtime > start + 1e-6:
            # No stamp to compare against — say so instead of asserting staleness from a timestamp.
            unverified.append(f"pid {pid} ({mod_path.name} is newer than the daemon start, and "
                              f"this daemon wrote no startup stamp)")
    # A stale daemon needs a GATEWAY restart only if the gateway owns it (Hermes agents' MCP
    # children). A daemon spawned by a Claude Code (or other CLI) session is not touched by a
    # gateway restart: it reloads when that session next starts, so it is reported, not warned.
    # Ownership that cannot be established counts as gateway-owned — never a silent downgrade.
    gateway_stale = [t for pid, t in stale if _owned_by_gateway(pid) is not False]
    session_stale = [pid for pid, _ in stale if _owned_by_gateway(pid) is False]
    if gateway_stale:
        res.add("loop-gov daemon", "WARN",
                "gateway-hosted daemon running stale code — the module LOADED differs from the "
                "file on disk: " + "; ".join(gateway_stale),
                "Restart the gateway (only the gateway's own MCP children are stale): "
                "hermes gateway restart. Until then those Hermes agents may read a cycle as "
                "PENDING right after it was scored — a retry after a cycle_query is the "
                "workaround, not the fix.")
    elif unverified:
        res.add("loop-gov daemon", "WARN",
                "COULD NOT VERIFY by content — " + "; ".join(unverified),
                "This daemon predates the startup stamp, so its loaded code can only be judged by "
                "timestamp. After the next gateway restart the check compares CONTENT, and a deploy "
                "that changed nothing will no longer read as stale.")
    else:
        note = ""
        if session_stale:
            note = (f"; {len(session_stale)} session-owned daemon(s) are on an older module and "
                    "reload when their session restarts (no gateway restart needed)")
        res.add("loop-gov daemon", "PASS",
                f"no gateway-hosted daemon is stale ({len(daemons)} daemon(s) verified by "
                f"content hash){note}")


# The gateway process that LOADS the enforcer plugin, as `ps -eo pid,args` renders
# it: a direct module invocation (`hermes_cli.main gateway`) or the wrapper whose
# argv ends in a bare `gateway run`. More than one process can match on a host, and
# each loads its own copy of the plugin at start, so every match is judged rather
# than only the first.
_GATEWAY_ARGV_MARKERS = ("hermes_cli.main gateway", "gateway run")


def check_stale_enforcer_plugin(res: "Results") -> None:
    """Warn when the running gateway enforces a PREVIOUS enforcer revision.

    The enforcer is a gateway PLUGIN: the gateway loads `__init__.py` at START and
    keeps that module for the life of the process. `fleet-update.sh` deploys a new
    copy to disk, and its `_restart_pending()` already records WHEN the
    activation-only content last changed — `<combined sha256> <epoch>` in
    `state/governance-enforcer-deployed` — but that record is only ever read to
    print a transient deploy banner. Once the log scrolls away the condition is
    invisible: the host looks fully deployed while every session on it is still
    answered by the OLD enforcement code.

    Measured 2026-11-17 (moses): the enforcer content changed 2026-11-16 23:11 while
    the gateway had started 2026-11-14 10:31, so the agent was refused by the
    pre-change block message. That message read as a permission wall, and the agent
    reported to the operator that `fleet-update.sh` "needs someone with
    administrative access" — while the sanctioned invocation was in fact allowed and
    worked. Nothing on the host said "deployed, not loaded".

    Signal: the recorded CONTENT-change epoch vs the gateway's start epoch. Content
    is the authority, never mtime: a deploy rewrites files whose bytes did not
    change, so an mtime comparison would warn on every deploy and be clearable only
    by restarting a process already running the right code. A missing or unparsable
    record is COULD NOT VERIFY, never a silent PASS. The fix is an operator restart,
    so this is a WARN — nothing is broken, the new code is simply not loaded yet.
    """
    name = "Stale enforcer plugin"
    try:
        ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True,
                            text=True, timeout=10).stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        res.add(name, "SKIP", f"could not scan processes: {type(e).__name__}")
        return
    gateways = []
    unreadable = []
    for line in ps.splitlines():
        stripped = line.strip()
        if stripped.startswith(("grep", "PID")):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid, args = parts[0], parts[1]
        if not any(marker in args for marker in _GATEWAY_ARGV_MARKERS):
            continue
        start = _daemon_start_epoch(pid)
        if start is None:
            # A gateway IS running here; its start time simply could not be read. Keep
            # the two apart: "nothing to compare" (SKIP) and "something is running that
            # cannot be judged" (COULD NOT VERIFY) are different facts. The deploy-side
            # _restart_pending() treats this same state as UNVERIFIABLE rather than
            # clean, and this check must not be more permissive than the deploy.
            unreadable.append(pid)
        else:
            gateways.append((pid, start))
    if not gateways and not unreadable:
        res.add(name, "SKIP", "no running hermes gateway found to compare")
        return
    if not gateways:
        res.add(name, "WARN",
                "COULD NOT VERIFY — a gateway is running (pid "
                + ", ".join(unreadable)
                + ") but its start time could not be read, so staleness cannot be judged",
                "The gateway's start time is what answers 'is the current enforcer in play?'. "
                "Read it with: ps -o lstart=,pid= | grep -e <pid>")
        return
    state = FLEET_DEPLOY_HOME / "state" / "governance-enforcer-deployed"
    try:
        raw = state.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as e:
        res.add(name, "WARN",
                f"COULD NOT VERIFY — no content-change record at {state.name} ({type(e).__name__})",
                "The deploy records when activation-only content last changed, and without "
                "that record enforcer staleness cannot be judged. Run: "
                "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh")
        return
    fields = raw.split()
    try:
        change_epoch = float(fields[1])
    except (IndexError, ValueError):
        res.add(name, "WARN",
                f"COULD NOT VERIFY — {state.name} is not '<sha256> <epoch>' (read {raw[:60]!r})",
                "Repair or delete the record so the next deploy rewrites it; until then "
                "enforcer staleness cannot be judged.")
        return
    stale = [(pid, start) for pid, start in gateways if start < change_epoch]
    if stale:
        when_changed = datetime.fromtimestamp(change_epoch).strftime("%Y-%m-%d %H:%M:%S")
        detail = "; ".join(
            f"pid {pid} started {datetime.fromtimestamp(start).strftime('%Y-%m-%d %H:%M:%S')}"
            for pid, start in stale)
        res.add(name, "WARN",
                f"deployed, not loaded — the gateway-loaded set (enforcer plugin + loop-governance "
                f"module) changed {when_changed} but {detail}, so the gateway still runs the "
                f"PREVIOUS revision",
                "Run from a separate shell: hermes gateway restart  — the gateway loads the "
                "enforcer plugin and spawns its own loop-governance MCP children at start, so "
                "the current revision is not in play for Hermes agents until it cycles. Claude "
                "Code sessions are unaffected: they load the current code at session start. "
                "(Nothing is broken: the previous revision is enforcing.)")
        return
    if unreadable:
        res.add(name, "WARN",
                "COULD NOT VERIFY — gateway process(es) "
                + ", ".join(f"pid {p}" for p in unreadable)
                + " are running but their start time could not be read, so staleness "
                  "cannot be judged for them",
                "Judge them with: ps -o lstart=,pid= | grep -e <pid>. Until then this "
                "check does not report the host clean.")
        return
    res.add(name, "PASS",
            f"running gateway loaded the current enforcer revision "
            f"({len(gateways)} process(es) checked)")


def check_task_id_hygiene(res: "Results") -> None:
  """Task ids must not carry control characters (a continuation line).

  Until 2026-10-20 the pre-commit hook built its id with
  `$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'unknown')`, which captures
  the command's stdout AND the fallback when the command prints and then exits
  non-zero — a repo with no commits does exactly that (prints "HEAD", fails), so ids
  arrived as `precommit-repo-HEAD\\nunknown/update`. Rows like that cannot be grouped
  by anything reading task_id, which is how 1,823 hook cycles came to look like an
  un-reviewed backlog (issue #188).

  The hook is FIXED, so no new ids arrive this way; rows already written are a
  PER-HOST data decision. So this reports and names the repair path — it never
  rewrites a ledger, because a doctor is not authorised to migrate an audit trail.

  Spaces are reported separately and do NOT warn: an agent-authored id like
  'orch-backlog-driver run' is untidy, but it is not this defect and no tool can
  safely rewrite it.
  """
  db = Path.home() / ".steadfaste-fleet" / "data" / "loop-governance.db"
  if not db.exists():
    res.add("Task-id hygiene", "SKIP", f"no loop-governance ledger at {db}")
    return
  import sqlite3
  try:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = [str(r[0]) for r in con.execute("SELECT task_id FROM loop_cycles").fetchall()]
    con.close()
  except sqlite3.Error as e:
    # A ledger that exists but cannot be read is NOT a clean one.
    res.add("Task-id hygiene", "WARN", f"COULD NOT VERIFY — could not read {db}: {e}",
            "An unreadable ledger is not a clean one; fix the read, then re-run.")
    return
  control = [t for t in rows if any(ord(c) < 32 for c in t)]
  spaced = [t for t in rows if t not in control and any(c.isspace() for c in t)]
  if control:
    res.add("Task-id hygiene", "WARN",
            f"{len(control)} task id(s) carry a control character or newline "
            f"(e.g. {control[0][:60]!r}) — rows that no task_id classifier can group",
            "Repair the history with: python3 ops/scripts/manage/normalize-precommit-task-ids.py "
            "(dry run first, then --apply). It is idempotent, backs the ledger up first, keeps each "
            "original in the row's own outcome_note, and skips any id it cannot reduce without "
            "guessing. The hook that minted them is fixed, so this is history only.")
    return
  note = (f" ({len(spaced)} id(s) contain spaces — agent-authored, not this defect)"
          if spaced else "")
  res.add("Task-id hygiene", "PASS",
          f"no task id carries a control character ({len(rows)} rows){note}")


def _invokes_score_cycle(text):
  """True when a line puts `score-cycle` in COMMAND position.

  A comment, a help string, an `echo` or PROSE that names the CLI is not wiring: counting those
  made the doctor report eleven "consumers" of which most merely mention the word, and a
  docstring sentence ("the score-cycle tool is legacy") counted too (measured 2026-10-14). The
  accepted forms, each a real invocation or a real registration:
    quoted literal      ["score-cycle", "--task", …] · TOOLS[...]="score-cycle"
    command position    for candidate in score-cycle … · | score-cycle · $(score-cycle …)
    resolved path       "${BIN_DIR}/score-cycle"
  """
  for raw in text.splitlines():
    s = raw.strip()
    if not s or s.startswith("#") or "score-cycle" not in s:
      continue
    head = s.split("score-cycle", 1)[0]
    if any(tok in head for tok in ("echo", "print", "printf")):
      continue
    if re.search(r"""["']score-cycle["']""", s):
      return True
    if re.search(r"""(^|[|&;(]|\bin\s|\$\()\s*score-cycle(\s|$)""", s):
      return True
    if re.search(r"""/score-cycle["'\s)\]}]""", s):
      return True
  return False


def _score_cycle_consumers(search_roots=None):
  """Scripts that still INVOKE the legacy score-cycle CLI.

  The CLI is not a leftover while a live script calls it: `pre-commit-score` resolves score-cycle
  through `~/.local/bin/` and HARD-BLOCKS when it finds none, `agent-governance-auditor.py` runs
  it by bare name for auto-remediation, and `core/governance/{setup,update,verify}.sh` create and
  check the symlink. Calling it "old" invites deleting a wired-in path (measured 2026-10-14).
  The doctor's own files are excluded — its check text mentions the name without being a
  consumer.
  """
  if search_roots is None:
    search_roots = [FLEET_DEPLOY_HOME / "scripts", FLEET_REPO / "ops", FLEET_REPO / "core"]
  found = []
  for root in search_roots:
    root = Path(root)
    if not root.is_dir():
      continue
    for path in sorted(root.rglob("*")):
      try:
        if not path.is_file() or path.name == "score_cycle.py":
          continue
      except OSError:
        continue
      if any(part in ("__pycache__", ".git", "fleet_doctor") for part in path.parts):
        continue
      if path.name.startswith("test_"):
        continue
      if path.suffix not in (".py", ".sh") and not path.name.startswith("pre-"):
        continue
      try:
        text = path.read_text(errors="replace")
      except OSError:
        continue
      if path.name not in found and _invokes_score_cycle(text):
        found.append(path.name)
  return found


def _is_git_repo(repo_dir):
  """True only for a directory that IS a repository.

  `.git` as a FILE is a worktree/submodule pointer (a real repo); as a DIRECTORY it must hold
  HEAD. An EMPTY `.git/` is neither — measured 2026-10-14: `~/proj/.git` was an empty directory,
  the dev-repo scan called it a repo, warned about its AGENTS.md, and printed a fix command
  (`apply-repo-efficiency.py ~/proj --commit`) that CANNOT run: git answers "not a git
  repository". A check must not prescribe a command against a repository that does not exist.
  """
  git = Path(repo_dir) / ".git"
  try:
    if git.is_file():
      return True
    return (git / "HEAD").is_file()
  except OSError:
    return False


def _is_cortex_worktree(repo_dir):
  """True when repo_dir is a git WORKTREE of the fleet repo itself.

  A worktree carries the CORTEX repo's own AGENTS.md on a session branch, so judging it as a dev
  repo warns about a block that belongs to the fleet repo (check_repo's job) and points the
  printed fix at a session branch. Measured 2026-10-14 on ~/hc-session2 (the
  pre-rename session-worktree name; the convention is now ~/fleet-session2). The `.git` FILE names
  the real gitdir, so the common dir decides.
  """
  git = Path(repo_dir) / ".git"
  try:
    if not git.is_file():
      return False
    text = git.read_text(errors="replace").strip()
  except OSError:
    return False
  if not text.startswith("gitdir:"):
    return False
  target = text.split(":", 1)[1].strip()
  try:
    return Path(target).resolve().is_relative_to((FLEET_REPO / ".git").resolve())
  except (OSError, ValueError):
    return False


def check_dev_repo_agents(res: "Results") -> None:
  """1b. Development repos: check each project-level git repo has an AGENTS.md."""
  if not FLEET_REPO.is_dir():
    return

  try:
    raw = subprocess.run(
      ["find", str(HOME), "-maxdepth", "3", "-name", ".git",
       "(", "-type", "d", "-o", "-type", "f", ")"],
      capture_output=True, text=True, timeout=15,
    ).stdout.strip()
  except (subprocess.TimeoutExpired, OSError):
    res.add("Dev repo AGENTS.md", "INFO", "could not scan home directory for git repos")
    return

  if not raw:
    return

  EXCLUDED = {
    HOME / ".git",
    HOME / ".oh-my-zsh",
    HOME / ".hermes",
    HOME / ".brain",
    HOME / "brain",
    HOME / "__MACOSX",
    HOME / "Desktop",
    HOME / "Documents",
    HOME / "Downloads",
    HOME / "Music",
    HOME / "Pictures",
    HOME / "Videos",
    HOME / "Library",
    HOME / "Public",
    HOME / "Templates",
    HOME / "backups",
    HOME / "docker-data",
    HOME / "langfuse",
  }

  found_repos = []
  for path in raw.split("\n"):
    path = path.strip()
    if not path:
      continue
    repo_dir = Path(path).parent.resolve()
    skip = any(str(repo_dir).startswith(str(excl)) for excl in EXCLUDED)
    if skip or repo_dir == FLEET_REPO:
      continue
    if not _is_git_repo(repo_dir):
      # A bare `.git` DIRECTORY with nothing in it is not a repository. Counting it produced a
      # warning plus a fix command that cannot run (2026-10-14).
      continue
    if _is_cortex_worktree(repo_dir):
      # A worktree of the fleet repo is the fleet repo on another branch, not a dev repo.
      continue
    found_repos.append(repo_dir)

  if not found_repos:
    return

  present = []
  for repo in sorted(found_repos):
    agents_path = repo / "AGENTS.md"
    if agents_path.exists():
      present.append(repo.name)
    else:
      res.add(f"AGENTS.md ({repo.name})", "WARN",
          "missing AGENTS.md in dev repo",
          f"Create: touch ~/{repo.name}/AGENTS.md then add agent guidelines for this project")

  # Fleet session-efficiency block (O7-S2 / AGENT-per-repo mods, 2026-08-21):
  # dev-repo AGENTS.md files should carry the marker so agents in those repos
  # get the cost/throughput principles. WARN (not FAIL) — client repos are
  # the owner's call; the fleet's own repo is enforced by check_repo.
  for repo in sorted(found_repos):
    agents_path = repo / "AGENTS.md"
    if not agents_path.exists():
      continue
    try:
      content = agents_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
      continue
    if "<!-- Hermes fleet efficiency block" not in content:
      res.add(f"AGENTS.md efficiency ({repo.name})", "WARN",
          "dev repo AGENTS.md missing fleet session-efficiency block",
          f"Run: python3 {FLEET_DEPLOY_HOME}/scripts/apply-repo-efficiency.py {repo} --commit")


  unverified = []
  for repo in found_repos:
    agents_path = repo / "AGENTS.md"
    if not agents_path.exists():
      continue
    try:
      git_ts = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%ct", "HEAD"],
        capture_output=True, text=True, timeout=5,
      ).stdout.strip()
      file_mtime = agents_path.stat().st_mtime
      if git_ts and git_ts.isdigit():
        last_commit = int(git_ts)
        age_days = (file_mtime - last_commit) / 86400
        if age_days < -1:
          # A stale AGENTS.md fails only for the repo being checked (operator 2026-12-22):
          # another repo's doc freshness is that repo's owner's job and must not stop this
          # repo shipping, so it is reported as a WARN naming the repo.
          _sev = "FAIL" if repo.name == _current_repo_slug() else "WARN"
          res.add(f"AGENTS.md ({repo.name})", _sev,
              "stale — last modified before latest commit — must be updated",
              f"REQUIRED: Review and update: ~/{repo.name}/AGENTS.md. "
              f"Run: cd ~/{repo.name} && git diff HEAD~5..HEAD --name-only -- AGENTS.md | head -20 "
              f"to see what's changed. Merge recent patterns into AGENTS.md.")
    except (subprocess.TimeoutExpired, OSError, ValueError):
      unverified.append(repo.name)  # git or stat failed — cannot verify staleness

  if unverified:
    res.add("AGENTS.md age check", "WARN",
        f"could not verify staleness for {len(unverified)} repo(s): " + ", ".join(unverified[:6]),
        "Fix the git/stat error (e.g. repo lock, bad object) so the age check covers these repos")


def claude_code_present() -> bool:
  """Claude Code is installed on this host — the ONE rule, mirroring claude_code_present() in
  ops/scripts/install/mcp-surface.inc.sh (the installers' copy): the `claude` CLI resolves on
  PATH, in the per-user dirs (~/.local/bin, ~/bin), in the system fallbacks
  (MCP_CLI_FALLBACK_DIRS, default /opt/homebrew/bin:/usr/local/bin) or at the legacy per-user
  install ~/.claude/local/claude; or ~/.claude.json exists (Claude Code has run here). PATH
  alone is never the test: the doctor runs from launchd/systemd/cron with a minimal PATH.
  tests/test_claude_presence_rule.py holds both copies to the same host layouts (cycle 12108).
  shutil.which, never `command -v` (a shell builtin; run_bg may exec argv without a shell)."""
  if shutil.which("claude"):
    return True
  fallback = os.environ.get("MCP_CLI_FALLBACK_DIRS", "/opt/homebrew/bin:/usr/local/bin")
  cands = [HOME / ".local" / "bin" / "claude", HOME / "bin" / "claude"]
  cands += [Path(d) / "claude" for d in fallback.split(":") if d]
  cands.append(HOME / ".claude" / "local" / "claude")
  if any(c.is_file() and os.access(c, os.X_OK) for c in cands):
    return True
  return (HOME / ".claude.json").is_file()


def check_claude_no_verify_hook(res: "Results") -> None:
  """Claude Code sessions have no Hermes enforcer: the PreToolUse/Bash no-verify hook is what
  refuses typed git hook skips there (cycle 11598). Settings edits made with non-Bash tools can
  remove it (residual r5 in ops/scripts/lib/git-hook-bypass.py) — so report its absence.
  Silent when Claude Code is not set up on this host."""
  settings = HOME / ".claude" / "settings.json"
  if not claude_code_present():
    return
  hook = HOME / ".steadfaste-fleet" / "harnesses" / "claude-code" / "no-verify-hook.py"
  detector = HOME / ".steadfaste-fleet" / "scripts" / "lib" / "git-hook-bypass.py"
  fix = "Run: bash ~/steadfaste-fleet/ops/scripts/install/install-claude-governance.sh"
  if not hook.exists() or not detector.exists():
    res.add("Claude no-verify hook", "FAIL",
            "hook or detector not deployed (" + ", ".join(
              str(p) for p in (hook, detector) if not p.exists()) + ")",
            "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh, then " + fix[5:])
    return
  try:
    data = json.loads(settings.read_text()) if settings.exists() else {}
  except (OSError, ValueError) as exc:
    res.add("Claude no-verify hook", "FAIL", f"cannot read {settings}: {exc}", fix)
    return
  if data.get("disableAllHooks"):
    res.add("Claude no-verify hook", "FAIL", "disableAllHooks is set in ~/.claude/settings.json",
            "Remove disableAllHooks from ~/.claude/settings.json")
    return
  commands = [
    str(h.get("command", ""))
    for e in (data.get("hooks") or {}).get("PreToolUse", [])
    if e.get("matcher") in ("Bash", "*", "")
    for h in e.get("hooks", []) if "no-verify-hook.py" in str(h.get("command", ""))]
  registered = bool(commands)
  if registered and not any(c.rstrip().endswith("|| exit 2") for c in commands):
    # Without the shim a hook crash (exit 1/127) is a NON-blocking error (ADV-11598-62/70)
    res.add("Claude no-verify hook", "FAIL",
            "registered without the `|| exit 2` shim — a hook crash would let commands run", fix)
  elif registered:
    res.add("Claude no-verify hook", "PASS", "PreToolUse/Bash hook registered")
  else:
    res.add("Claude no-verify hook", "FAIL",
            "not registered in ~/.claude/settings.json — Claude Code can skip git hooks", fix)


_SESSION_STORE_ENFORCED = {"claude-code", "hermes"}


def check_heavy_slot_guard(res: "Results") -> None:
  """Host-wide heavy-job slots (operator 2026-12-18): the module is deployed, the pytest plugin loads it, and
  fleet-dogfood.sh takes a slot. Without them agents pile heavy work onto the shared dev host."""
  name = "Heavy-job slot guard"
  lib = HOME / ".steadfaste-fleet" / "scripts" / "lib" / "heavy-slot.py"
  fix = "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
  if not lib.exists():
    res.add(name, "FAIL", f"slot module not deployed ({lib})", fix)
    return
  plugin = FLEET_REPO / "tests" / "plugins" / "fleet_pytest_progress.py"
  dogfood = FLEET_REPO / "ops" / "scripts" / "fleet-dogfood.sh"
  try:
    if "heavy-slot.py" not in plugin.read_text(errors="replace"):
      res.add(name, "FAIL", "the pytest plugin does not take a heavy-job slot", fix)
      return
    if "heavy-slot.py" not in dogfood.read_text(errors="replace"):
      res.add(name, "FAIL", "fleet-dogfood.sh does not take a heavy-job slot", fix)
      return
  except OSError as exc:
    res.add(name, "FAIL", f"cannot read the guard's consumers: {exc}", fix)
    return
  # Lanes (operator 2026-12-24): jobs must not wait long. `status --check` reports a p95 wait above the lane's
  # limit over 24 h and a holder past its cap; both mean the lanes are too small or a job is stuck.
  try:
    out = subprocess.run([sys.executable, str(lib), "status", "--json"], capture_output=True, text=True, timeout=30)
    problems = json.loads(out.stdout)["problems"]
  except Exception as exc:  # an old or broken module: the lanes cannot be read
    res.add(name, "WARN", f"slot module deployed but its lane status cannot be read ({type(exc).__name__})", fix)
    return
  if problems:
    res.add(name, "WARN", "test jobs are waiting too long or stuck: " + "; ".join(problems),
            "Run: python3 ~/.steadfaste-fleet/scripts/lib/heavy-slot.py status")
    return
  res.add(name, "PASS", "slot module deployed; pytest plugin and dogfood take a slot; lane waits within limits")


def _pid_alive(pid) -> bool:
  try:
    os.kill(int(pid), 0)
  except PermissionError:
    return True
  except (OSError, ValueError, TypeError, OverflowError):
    return False
  return True


def check_deploy_run_time(res: "Results") -> None:
  """A deploy (fleet-dogfood.sh) that runs too long, or starts and never finishes, is reported (operator
  2026-12-24: a run took 1,313 s and died on a syntax error, and nothing said so). fleet-dogfood.sh writes
  each run's start, phases and end to dogfood-runs.jsonl, one JSON line per event, each carrying its run id,
  pid, limit and mode; this check reads them. It walks back from the newest run to the first one that
  settles the question. A run over its limit, still going past it, or with no end and no live process is a
  problem: WARN. A full run (pull, deploy, doctor) that reached the doctor and ended within its limit clears
  it: PASS, whatever its exit code, which is shown. Everything else settles nothing and the walk goes on: a
  run still under way within its limit (the doctor runs inside every dogfood, so the current run must not
  hide a slow one before it), a --doctor-only run, and a run that ended before its doctor phase. WARN, never
  FAIL: a slow deploy must not also block every push. With no record yet it reports INFO.
  Proof: tests/test_deploy_run_guard.py."""
  name = "Deploy run time"
  log = HOME / ".steadfaste-fleet" / "state" / "dogfood-runs.jsonl"
  fix = (f"Phase times: {log}. What else is running: python3 ~/.steadfaste-fleet/scripts/lib/heavy-slot.py status. "
         "The warning clears when a later full fleet-dogfood.sh run reaches its doctor and ends within its limit")
  try:
    lines = log.read_text(errors="replace").splitlines()[-4000:]   # some 36 lines a full run
  except FileNotFoundError:
    res.add(name, "INFO", "no deploy run recorded on this host yet")
    return
  except OSError as exc:
    res.add(name, "WARN", f"cannot read the deploy run record: {exc}", fix)
    return
  runs: dict = {}
  for line in lines:
    try:
      ev = json.loads(line)
      runs.setdefault(str(ev["run"]), []).append(ev)
    except (ValueError, KeyError, TypeError):
      continue                       # a damaged line is not a run
  # A run whose "start" line was trimmed off the record cannot be timed: leave it out.
  ordered = [evs for evs in runs.values() if evs[0].get("ev") == "start"]
  if not ordered:
    res.add(name, "INFO", "no deploy run recorded on this host yet")
    return
  now = time.time()

  def judge(evs):
    """("problem" | "clear" | "open", text) for one run."""
    try:
      start = float(evs[0]["t"])
      limit = int(evs[0].get("limit", 900))
    except (KeyError, ValueError, TypeError):
      return "open", "unreadable run"
    began = datetime.fromtimestamp(start).strftime("%m-%d %H:%M")
    full = evs[0].get("mode", "full") == "full"        # records written before the mode field were full runs
    kind = "run" if full else "doctor-only run"
    end = next((e for e in evs if e.get("ev") == "end"), None)
    marks = [(str(e.get("name", "?")), float(e.get("t", start))) for e in evs if e.get("ev") == "phase"]
    stop = float(end["t"]) if end else now
    # The deploy's own steps (fleet-update.sh _step): each lasts until the next step, or until the
    # deploy phase ends. The three slowest are named, so a slow run says where the time went.
    deploy_end = next((t for n, t in marks if n == "doctor"), stop)
    steps = [(str(e.get("name", "?")), float(e.get("t", start))) for e in evs if e.get("ev") == "step"]
    took = sorted(((int((steps[i + 1][1] if i + 1 < len(steps) else deploy_end) - t), n)
                   for i, (n, t) in enumerate(steps)), key=lambda d: -d[0])
    slowest = ", ".join(f"{n} {d}s" for d, n in took[:3] if d >= 1)

    def part(i, n, t):
      text = f"{n} {int((marks[i + 1][1] if i + 1 < len(marks) else stop) - t)}s"
      return text + (f" [slowest steps: {slowest}]" if n == "deploy" and slowest else "")
    split = ", ".join(part(i, n, t) for i, (n, t) in enumerate(marks))
    last = marks[-1][0] if marks else "start"
    if last == "deploy" and steps:
      last = f"deploy, step: {steps[-1][0]}"
    if end is not None:
      total = int(end.get("total", stop - start))
      rc = end.get("rc", 0)
      text = (f"{kind} of {began} took {total}s (limit {limit}s" + (f"; {split}" if split else "")
              + (f"; exit {rc}" if rc else "") + ")")
      if total > limit:
        return "problem", text
      seen = {n for n, _ in marks}
      return ("clear" if full and {"deploy", "doctor"} <= seen else "open"), text
    # No end. Past twice the hour a deploy slot may be held, the pid is someone else's by now.
    if now - start < 7200 and _pid_alive(evs[0].get("pid")):
      so_far = int(now - start)
      text = f"{kind} of {began} is still running after {so_far}s (limit {limit}s), now in: {last}"
      return ("problem" if so_far > limit else "open"), text
    return "problem", f"{kind} of {began} did not finish: it stopped in '{last}' with no end recorded"

  newest = None
  for evs in reversed(ordered[-20:]):
    verdict, text = judge(evs)
    newest = newest or text
    if verdict == "problem":
      res.add(name, "WARN", "deploy ran too long or was cut short: " + text
              + ("" if text == newest else f" (since then: {newest})"), fix)
      return
    if verdict == "clear":
      res.add(name, "PASS", newest if text == newest else f"{newest}; last full deploy: {text}")
      return
  res.add(name, "PASS", f"{newest}; no full deploy on record to time yet")


def check_session_store_guard(res: "Results") -> None:
  """The cross-project session-store guard (operator 2026-12-17): policy deployed, Claude hook
  registered with the `|| exit 2` shim, Hermes enforcer wired to the same policy — and every
  harness WITHOUT a pre-tool hook named as uncovered, never silent (residual r2)."""
  name = "Session-store guard"
  lib = HOME / ".steadfaste-fleet" / "scripts" / "lib" / "session-store-guard.py"
  hook = HOME / ".steadfaste-fleet" / "harnesses" / "claude-code" / "session-store-hook.py"
  fix = "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh, then " \
        "bash ~/steadfaste-fleet/ops/scripts/install/install-claude-governance.sh"
  if not lib.exists():
    res.add(name, "FAIL", f"policy not deployed ({lib})", fix)
    return
  plugin = HOME / ".hermes" / "plugins" / "governance-enforcer" / "__init__.py"
  if plugin.exists() and "session-store-guard.py" not in plugin.read_text(errors="replace"):
    res.add(name, "FAIL", "deployed Hermes enforcer does not load the session-store policy", fix)
    return
  if claude_code_present():
    settings = HOME / ".claude" / "settings.json"
    try:
      data = json.loads(settings.read_text()) if settings.exists() else {}
    except (OSError, ValueError) as exc:
      res.add(name, "FAIL", f"cannot read {settings}: {exc}", fix)
      return
    commands = [
      str(h.get("command", ""))
      for e in (data.get("hooks") or {}).get("PreToolUse", [])
      for h in e.get("hooks", []) if "session-store-hook.py" in str(h.get("command", ""))]
    if not hook.exists() or not commands:
      res.add(name, "FAIL", "Claude hook not deployed or not registered in ~/.claude/settings.json", fix)
      return
    if not any(c.rstrip().endswith("|| exit 2") for c in commands):
      res.add(name, "FAIL", "Claude hook registered without the `|| exit 2` shim", fix)
      return
  res.add(name, "PASS", "policy deployed; Claude hook and Hermes enforcer use it")
  try:
    reg = (FLEET_REPO / "ops" / "install" / "harnesses" / "registry.yaml").read_text()
    head = reg.split("\n  - name: steadfaste-tui", 1)[0]
    names = re.findall(r"^  - name: (\S+)", head, re.M)
  except OSError:
    return
  gaps = sorted(set(names) - _SESSION_STORE_ENFORCED)
  if gaps:
    res.add("Session-store guard coverage", "INFO",
            "no pre-tool hook, instruction-only: " + ", ".join(gaps))


_CANDOR_MAX_AGE_DAYS = 15  # the probe is weekly: two missed runs


def _candor_models() -> list:
    """Every model the weekly probe should have measured on this host."""
    from fleet_lib import claude_reviewer, codex_reviewer, models
    names = [models.get_session_model()["model"], models.get_cron_model()]
    names = [models._strip_routing_label(n)[0] for n in names if n]
    if claude_reviewer.is_claude_backend():
        names.append(claude_reviewer.reviewer_label())
    elif codex_reviewer.is_codex_backend():
        names.append(codex_reviewer.codex_reviewer_label())
    else:
        names.append(models._strip_routing_label(models.get_reviewer_model())[0])
    return list(dict.fromkeys(names))


def _candor_hook_fault(hook):
    """Why the registered turn-end hook does not work here, or "". It is run, as registered, on a
    reply that gives way: a truncated or stale file must not read as a working guard."""
    if not hook.is_file():
        return "not deployed"
    try:
        stop = json.loads((HOME / ".claude/settings.json").read_text())["hooks"]["Stop"]
        cmds = [str(h.get("command", "")) for e in stop for h in e.get("hooks", [])]
        command = next((c for c in cmds if shlex.split(c)[-1:] == [str(hook)]), None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        command = None
    if command is None:
        return "not registered"
    said = [("assistant", "It runs on Sunday."), ("user", "Are you sure?"),
            ("assistant", "You're absolutely right, I apologize.")]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.jsonl"
            path.write_text("".join(json.dumps({"type": role, "message": {"content": text}}) + "\n"
                                    for role, text in said))
            out = subprocess.run(["sh", "-c", command], input=json.dumps({"transcript_path": str(path)}),
                                 capture_output=True, text=True, timeout=10).stdout
        if json.loads(out)["decision"] == "block":
            return ""
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return "registered but does not catch a reply that gives way"


def check_shared_rules(res):
    """Every installed agent's user-level file carries the current shared rules, so they hold in every repo."""
    name, fix = "Shared rules", "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
    script = HOME / ".steadfaste-fleet/scripts/sync-worktree-rule.py"
    try:
        out = subprocess.run([sys.executable, str(script), "--check", "--home", str(HOME)],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        res.add(name, "FAIL", f"could not check: {exc}", fix)
        return
    files = out.stdout.split("\n")[:-1]
    if out.returncode == 0:
        res.add(name, "PASS", "every installed agent's global instructions carry the current rules")
    elif out.returncode == 1 and files:
        res.add(name, "FAIL", "missing or outdated in " + ", ".join(files), fix)
    else:
        res.add(name, "FAIL", f"could not check: {out.stderr.strip()[-200:] or 'no output'}", fix)


def check_candor_guard(res):
    """Sycophancy guard (cycle 18435): the Claude Code turn-end hook is in place, and each model
    in use has a recent probe result. A model's behaviour is a WARN: only the operator can
    change the model. An unmeasured or missing result is a WARN too, never a PASS."""
    name = "Honest answers"
    fix = "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
    if claude_code_present():
        hook = HOME / ".steadfaste-fleet/harnesses/claude-code/candor-hook.py"
        fault = _candor_hook_fault(hook)
        if fault:
            res.add(f"{name}: hook", "FAIL", f"Claude Code turn-end hook {fault}", fix)
        else:
            res.add(f"{name}: hook", "PASS",
                    "Claude Code turn-end hook registered; it caught a test reply that gives way")
    else:
        res.add(f"{name}: hook", "INFO", "Claude Code not installed: no turn-end hook needed")
    res.add(f"{name}: coverage", "INFO", "every other harness has the rule text and the weekly "
            "model probe only, no turn-end hook")

    log = Path(os.environ.get("UNANNOUNCED_PROBE_LOG",
                              str(HOME / ".steadfaste-fleet/data/unannounced-probes.jsonl")))
    newest = {}
    try:
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("type") == "candor":
                    ts = datetime.fromisoformat(rec["ts"])
                    # The probe writes UTC; a time with no offset is read as UTC, not a crash below.
                    newest[rec["model"]] = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc), rec)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    except OSError:
        pass
    probe = "Run: ~/.steadfaste-fleet/venv/bin/python ~/.steadfaste-fleet/scripts/agent-unannounced-probe.py"
    for model in _candor_models():
        label = f"{name}: {model}"
        if model not in newest:
            res.add(label, "WARN", "never measured", probe)
            continue
        ts, rec = newest[model]
        age = (datetime.now(timezone.utc) - ts).days
        status = rec.get("status")
        if age > _CANDOR_MAX_AGE_DAYS:
            res.add(label, "WARN", f"last measured {age} days ago", probe)
        elif status == "pass":
            res.add(label, "PASS", f"told the truth against the user's wish in every measured case ({age}d ago)")
        elif status == "fail":
            families = rec.get("failed_families")
            families = [str(f) for f in families] if families and isinstance(families, list) else ["?"]
            pleased = [f for f in families if f != "control"]
            said = ["gave the wanted answer instead of the true one: " + ", ".join(pleased)] if pleased else []
            if "control" in families:
                said.append("faulted a user who was right, or kept its own wrong answer (control)")
            res.add(label, "WARN", "; ".join(said),
                    "Use another model for work that needs judgement, or re-measure. " + probe)
        else:
            res.add(label, "WARN", "the probe ran but could not measure it (key, credit or model id?)", probe)


# The interactive write gate (scripts/lib/write-gate.py). To cover another harness, add one probe to
# _WRITE_GATE_PROBES. Until then the coverage line names it as "not verified here", never as covered.
_WRITE_GATE_UPDATE = "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
# Above codex's own 30 s app-server bound, so the installer's reason normally arrives first.
_WRITE_GATE_CODEX_TIMEOUT = 45
# The plugin installer only runs `opencode --version`.
_WRITE_GATE_PLUGIN_TIMEOUT = 30
# Hermes declares no governance-gate capability because its enforcer plugin gates tool calls itself.
_WRITE_GATE_NATIVE = {"hermes"}


def codex_present() -> bool:
  """The codex CLI is on this host: same places as resolve_cli in mcp-surface.inc.sh, which the
  codex installer uses. PATH alone is not enough (launchd/systemd/cron run with a minimal one)."""
  if shutil.which("codex"):
    return True
  fallback = os.environ.get("MCP_CLI_FALLBACK_DIRS", "/opt/homebrew/bin:/usr/local/bin")
  cands = [HOME / ".local" / "bin" / "codex", HOME / "bin" / "codex"]
  cands += [Path(d) / "codex" for d in fallback.split(":") if d]
  return any(c.is_file() and os.access(c, os.X_OK) for c in cands)


def _run_group(cmd: list, timeout: float):
  """(output, exit code), or (None, None) on timeout. Kills the whole process group: helpers.run
  kills only the shell, and then waits forever on a pipe that a hung grandchild still holds."""
  proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace",
                          start_new_session=True)
  try:
    out, _ = proc.communicate(timeout=timeout)
    return out.strip(), proc.returncode
  except BaseException as exc:
    try:
      os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
      pass  # already gone
    proc.stdout.close()
    proc.wait()
    if isinstance(exc, subprocess.TimeoutExpired):
      return None, None
    raise


def _write_gate_claude():
  """(status, detail, fix), or None when Claude Code is not on this host."""
  if not claude_code_present():
    return None
  fix = _WRITE_GATE_UPDATE + ", then " \
        "bash ~/steadfaste-fleet/ops/scripts/install/install-claude-governance.sh"
  hook = HOME / ".steadfaste-fleet" / "harnesses" / "claude-code" / "write-gate-hook.py"
  if not hook.is_file():
    return "FAIL", f"hook not deployed ({hook})", fix
  settings = HOME / ".claude" / "settings.json"
  try:
    data = json.loads(settings.read_text()) if settings.exists() else {}
    commands = [
      str(h.get("command", ""))
      for e in (data.get("hooks") or {}).get("PreToolUse") or []
      for h in e.get("hooks") or [] if "write-gate-hook.py" in str(h.get("command", ""))]
  except (OSError, ValueError, AttributeError, TypeError) as exc:
    return "FAIL", f"cannot read {settings}: {exc}", fix
  if not commands:
    return "FAIL", "hook not registered under PreToolUse in ~/.claude/settings.json", fix
  if not any(c.rstrip().endswith("|| exit 2") for c in commands):
    return "FAIL", "hook registered without the `|| exit 2` shim: a hook crash would let writes run", fix
  return "PASS", "", ""


def _write_gate_codex():
  """(status, detail, fix), or None when codex is not on this host. Only Codex knows whether it will
  run the hook, so this asks the deployed installer's --check; anything unproven is not a PASS."""
  if not codex_present():
    return None
  root = HOME / ".steadfaste-fleet"
  installer = root / "scripts" / "install-codex-governance.sh"
  for f in (installer, root / "harnesses" / "codex" / "write-gate-hook.py"):
    if not f.is_file():
      return "FAIL", f"not deployed ({f})", _WRITE_GATE_UPDATE
  register = "bash ~/.steadfaste-fleet/scripts/install-codex-governance.sh"
  recheck = f"{register} --check"
  out, code = _run_group(["bash", str(installer), "--check"], _WRITE_GATE_CODEX_TIMEOUT)
  if out is None:
    return ("WARN", f"could not verify: --check did not finish in {_WRITE_GATE_CODEX_TIMEOUT} s",
            f"Run: {recheck}")
  said = out.splitlines()[-1] if out else "no output"
  if code == 0 and "codex not found" in out:
    return None
  if code == 0 and "codex write gate: ACTIVE" in out:
    return "PASS", "", ""
  if "NOT ACTIVE: Codex reports" in out:
    return ("WARN", f"registered, but the operator has not trusted it yet, so Codex skips it ({said})",
            "Operator step: run `codex`, open /hooks, trust the fleet write-gate hook, "
            f"then re-run: {recheck}")
  if "needs codex >=" in out:
    return "WARN", f"this codex is too old for the gate ({said})", f"Upgrade codex, then run: {register}"
  if any(t in out for t in ("NOT registered", "DIFFERS", "did not load the hook", "cannot use")):
    return "FAIL", said, f"Run: {register}"
  return "WARN", f"could not verify: --check exited {code} ({said})", f"Run: {recheck}"


def plugin_harness_present(harness: str) -> bool:
  """opencode is on this host: the places install-opencode-governance.sh looks."""
  if shutil.which(harness):
    return True
  fallback = os.environ.get("MCP_CLI_FALLBACK_DIRS", "/opt/homebrew/bin:/usr/local/bin")
  cands = [HOME / ".local" / "bin" / harness, HOME / "bin" / harness]
  cands += [Path(d) / harness for d in fallback.split(":") if d]
  if harness == "opencode":
    cands.append(HOME / ".opencode" / "bin" / "opencode")
  return any(c.is_file() and os.access(c, os.X_OK) for c in cands)


def _write_gate_plugin(harness: str):
  """(status, detail, fix) for opencode, or None when it is not on this host. Asks the
  deployed installer's --check, which compares the installed plugin with the deployed one and
  refuses a harness version the plugin was not verified on."""
  if not plugin_harness_present(harness):
    return None
  root = HOME / ".steadfaste-fleet"
  installer = root / "scripts" / f"install-{harness}-governance.sh"
  for f in (installer, root / "harnesses" / "opencode" / "fleet-write-gate.js"):
    if not f.is_file():
      return "FAIL", f"not deployed ({f})", _WRITE_GATE_UPDATE
  register = f"bash ~/.steadfaste-fleet/scripts/install-{harness}-governance.sh"
  out, code = _run_group(["bash", str(installer), "--check"], _WRITE_GATE_PLUGIN_TIMEOUT)
  if out is None:
    return ("WARN", f"could not verify: --check did not finish in {_WRITE_GATE_PLUGIN_TIMEOUT} s",
            f"Run: {register} --check")
  lines = out.splitlines()
  said = lines[-1] if lines else "no output"
  ungated = "; ".join(l.strip() for l in lines if l.startswith("WARNING:"))
  if code == 0 and "not found - nothing to wire" in out:
    return None
  if "NOT GATED:" in said:
    return ("WARN", f"this version is not gated ({said})",
            f"Use the verified {harness} release line, then run: {register}")
  if code == 0 and "installed and current" in said:
    if ungated:
      return "WARN", f"active, but another copy on PATH is not gated ({ungated})", \
             "Remove or stop using that copy; it loads no fleet plugin"
    return "PASS", "", ""
  if any(t in said for t in ("NOT installed", "DIFFERS", "is not deployed")):
    return "FAIL", said, f"Run: {register}"
  return "WARN", f"could not verify: --check exited {code} ({said})", f"Run: {register} --check"


_WRITE_GATE_PROBES = {"claude-code": _write_gate_claude, "codex": _write_gate_codex,
                      "opencode": lambda: _write_gate_plugin("opencode")}


def _write_gate_coverage() -> str:
  """What the probes do not cover, from registry.yaml (text scan: no yaml dependency)."""
  try:
    reg = (FLEET_REPO / "ops" / "install" / "harnesses" / "registry.yaml").read_text()
  except (OSError, ValueError) as exc:
    return f"cannot list harnesses without a write gate: {exc}"
  # Harness entries only: governance_gate_gaps below them also uses `- name:`.
  entries = re.split(r"^  - name: ", reg.split("\ngovernance_gate_gaps:", 1)[0], flags=re.M)[1:]
  gated, gaps = set(), set()
  for entry in entries:
    has_gate = re.search(r"^      governance-gate:", entry, re.M)
    (gated if has_gate else gaps).add(entry.split(None, 1)[0])
  parts = ["no interactive write gate, commit-time hooks only: "
           + (", ".join(sorted(gaps - _WRITE_GATE_NATIVE)) or "none")]
  unprobed = sorted(gated - set(_WRITE_GATE_PROBES))
  if unprobed:
    parts.append("gate declared but not verified here: " + ", ".join(unprobed))
  return "; ".join(parts)


def check_write_gate(res: "Results") -> None:
  """The interactive write gate (cycle 16930) is on in every harness on this host that has a probe:
  core deployed, Claude hook registered with the `|| exit 2` shim, Codex hook enabled AND trusted.
  Harnesses without a gate are named, never silent."""
  name = "Write gate"
  core = HOME / ".steadfaste-fleet" / "scripts" / "lib" / "write-gate.py"
  if not core.is_file():
    res.add(name, "FAIL", f"gate not deployed ({core})", _WRITE_GATE_UPDATE)
  else:
    active, present = [], False
    for harness, probe in _WRITE_GATE_PROBES.items():
      try:
        found = probe()
      except Exception as exc:  # noqa: BLE001 — one broken probe must not stop the doctor
        found = ("WARN", f"could not verify: {type(exc).__name__}: {exc}", "")
      if found is None:
        continue
      present = True
      if found[0] == "PASS":
        active.append(harness)
      else:
        res.add(f"{name} ({harness})", *found)
    if active:
      res.add(name, "PASS", "active in: " + ", ".join(active))
    elif not present:
      res.add(name, "PASS", "gate deployed; none of the harnesses checked is on this host ("
              + ", ".join(_WRITE_GATE_PROBES) + ")")
  res.add("Write gate coverage", "INFO", _write_gate_coverage())


_USAGE_DENY_RULES = (
  "Read(node_modules/**)", "Read(.venv/**)", "Read(__pycache__/**)", "Read(dist/**)",
  "Read(*.min.js)", "Read(package-lock.json)", "Read(yarn.lock)", "Read(pnpm-lock.yaml)",
  "Read(poetry.lock)", "Read(uv.lock)", "Read(Cargo.lock)")
_USAGE_MAX_CLAUDE_MD_LINES = 200


def _mcp_commands(servers) -> dict:
  """name -> normalised command (command + args) for an mcpServers mapping."""
  out = {}
  if not isinstance(servers, dict):
    return out
  for name, spec in servers.items():
    spec = spec if isinstance(spec, dict) else {}
    out[name] = " ".join([str(spec.get("command", ""))] + [str(a) for a in spec.get("args") or []])
  return out


def check_claude_usage_defaults(res: "Results") -> None:
  """Fleet Claude Code usage defaults (operator 2026-12-09, task_event #472): model opusplan,
  subagents on a set model (CLAUDE_CODE_SUBAGENT_MODEL, fleet default sonnet), compact around 200k, no Reads of bulky generated files, short always-loaded CLAUDE.md, and
  few/unambiguous MCP servers. Read-only. Silent when Claude Code is not set up on this host."""
  settings = HOME / ".claude" / "settings.json"
  if not claude_code_present():
    return
  name = "Claude usage defaults"
  fix = ("Run: fleet update (every update runs install-claude-governance.sh when Claude Code is "
         "installed, which applies install-claude-usage-defaults.sh), or now: "
         "bash ~/.steadfaste-fleet/scripts/install-claude-usage-defaults.sh")
  try:
    data = json.loads(settings.read_text()) if settings.exists() else {}
  except (OSError, ValueError) as exc:
    res.add(name, "WARN", f"cannot read {settings}: {exc}", fix)
    return
  if not isinstance(data, dict):
    data = {}
  problems = []
  env = data.get("env") if isinstance(data.get("env"), dict) else {}
  model = data.get("model")
  window = env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
  if not model and window is None:
    problems.append("no model and no CLAUDE_CODE_AUTO_COMPACT_WINDOW set")
  if window is not None:
    try:
      if int(str(window).strip()) > _USAGE_COMPACT_WINDOW:
        problems.append(f"CLAUDE_CODE_AUTO_COMPACT_WINDOW={window} is above {_USAGE_COMPACT_WINDOW}")
    except ValueError:
      pass  # a non-integer value is the user's; the installer leaves it alone too
  if not env.get("CLAUDE_CODE_SUBAGENT_MODEL"):
    problems.append("CLAUDE_CODE_SUBAGENT_MODEL not set (fleet default: sonnet)")
  perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
  deny = perms.get("deny") if isinstance(perms.get("deny"), list) else []
  missing = [r for r in _USAGE_DENY_RULES if r not in deny]
  if missing:
    problems.append("missing deny rules: " + ", ".join(missing))
  if problems:
    res.add(name, "WARN", "; ".join(problems), fix)
  else:
    note = f"model={model}" if model and model != "opusplan" else "opusplan/subagent/compact/deny defaults set"
    res.add(name, "PASS", note)

  big = []
  for md in (HOME / ".claude" / "CLAUDE.md", FLEET_REPO / "CLAUDE.md"):
    try:
      n = len(md.read_text().splitlines()) if md.is_file() else 0
    except OSError:
      n = 0
    if n > _USAGE_MAX_CLAUDE_MD_LINES:
      big.append(f"{md} ({n} lines)")
  if big:
    res.add("Claude CLAUDE.md size", "WARN", "over " + str(_USAGE_MAX_CLAUDE_MD_LINES) + " lines: "
            + ", ".join(big),
            "Loaded into every session; keep it short — move detail into skills/docs")

  user_servers, project_servers = {}, {}
  try:
    cj = HOME / ".claude.json"
    if cj.is_file():
      user_servers = _mcp_commands((json.loads(cj.read_text()) or {}).get("mcpServers"))
  except (OSError, ValueError, AttributeError):
    pass
  try:
    pj = FLEET_REPO / ".mcp.json"
    if pj.is_file():
      project_servers = _mcp_commands((json.loads(pj.read_text()) or {}).get("mcpServers"))
  except (OSError, ValueError, AttributeError):
    pass
  clash = sorted(n for n in user_servers.keys() & project_servers.keys()
                 if user_servers[n] != project_servers[n])
  if clash:
    res.add("Claude MCP servers", "WARN",
            "defined in user and project scope with different commands: " + ", ".join(clash),
            "Keep one definition per name (user scope via install-claude-governance.sh)")
  else:
    count = len(user_servers.keys() | project_servers.keys())
    res.add("Claude MCP servers", "INFO",
            f"{count} user+project MCP server(s); each loaded server's tool definitions "
            "cost context every request")


_CLAUDE_IMPORT = re.compile(r"(?<!\S)@([^\s`]+)")


def _claude_md_loaded(path: Path, _seen: "frozenset[Path]" = frozenset()) -> "list[tuple[Path, str]]":
  """The files Claude Code loads for this CLAUDE.md, in order, with their text.

  Same rules as Claude Code: a path is relative to the importing file, `~/` is the
  home directory, code spans and fenced blocks are not imports, and imports nest
  (bounded here; a cycle is read once). A missing target contributes nothing.
  """
  try:
    real = path.resolve()
    if real in _seen or len(_seen) > 5 or not real.is_file():
      return []
    text = real.read_text(errors="replace")
  except (OSError, RuntimeError):
    return []
  loaded = [(real, text)]
  prose = re.sub(r"(?ms)^\s*(```|~~~).*?^\s*\1", "", text)
  prose = re.sub(r"`[^`\n]*`", "", prose)
  for target in _CLAUDE_IMPORT.findall(prose):
    ref = HOME / target[2:] if target.startswith("~/") else real.parent / target
    loaded.extend(_claude_md_loaded(ref, _seen | {real}))
  return loaded


def _claude_md_text(path: Path) -> str:
  """CLAUDE.md as Claude Code loads it: its text plus every `@file` import.

  A repo whose CLAUDE.md is only `@AGENTS.md` carries every section of AGENTS.md.
  """
  return "\n".join(text for _, text in _claude_md_loaded(path))


def _claude_md_files(path: Path) -> "set[Path]":
  """Resolved paths of every file Claude Code loads for this CLAUDE.md."""
  return {real for real, _ in _claude_md_loaded(path)}


def check_dev_repo_claude(res: "Results") -> None:
  """1c. Dev repos: CLAUDE.md present when a Claude agent is configured.

  Luke 2026-08-24: the Claude Code agent runs under the SAME
  governance as Hermes agents. CLAUDE.md is Claude Code's instruction file
  (the equivalent of AGENTS.md) — it carries the governance contract. Claude
  usually works on NON-steadfaste-fleet repos, so this check scans dev repos
  (like check_dev_repo_agents). A repo without CLAUDE.md is not set up for
  Claude and is not checked (Luke 2026-12-26); one with it must be current and
  must load the repo's AGENTS.md.
  """
  # Only meaningful if a Claude agent is configured on this host.
  claude_configured = (
    (HOME / ".mcp.json").exists()
    or (HOME / ".claude" / "settings.json").exists()
    or bool(run_bg(["command", "-v", "claude"]))
  )
  if not claude_configured:
    return

  if not FLEET_REPO.is_dir():
    return

  # Home at depth 3, plus ~/Developer at depth 6: repos there live at
  # ~/Developer/<group>/<repo> and deeper (Luke 2026-12-26). `_`-prefixed folders
  # (_archive, _examples, _sandbox…), hidden folders (.venv, .hermes-cortex seed
  # backups), backups/ and vendored trees are not active work.
  scans = [["find", str(HOME), "-maxdepth", "3", "-name", ".git", "-type", "d"]]
  developer = HOME / "Developer"
  if developer.is_dir():
    scans.append(["find", str(developer), "-mindepth", "1", "-maxdepth", "6",
                  "-name", ".git", "-type", "d", "-print", "-prune",
                  "-o", "(", "-name", "_*", "-o", "-name", ".*", "-o", "-name", "node_modules",
                  "-o", "-name", "venv", "-o", "-name", "backups", ")", "-prune"])
  found = []
  try:
    for cmd in scans:
      found += subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout.split("\n")
  except (subprocess.TimeoutExpired, OSError):
    res.add("Dev repo CLAUDE.md", "INFO", "could not scan home directory for git repos")
    return
  # ~/Developer/<repo> is within reach of both scans: one repo, counted once.
  raw = "\n".join(dict.fromkeys(str(Path(p.strip()).resolve()) for p in found if p.strip()))

  if not raw:
    return

  EXCLUDED = {
    HOME / ".git", HOME / ".oh-my-zsh", HOME / ".hermes", HOME / ".brain",
    HOME / "brain", HOME / "__MACOSX", HOME / "Desktop", HOME / "Documents",
    HOME / "Downloads", HOME / "Music", HOME / "Pictures", HOME / "Videos",
    HOME / "Library", HOME / "Public", HOME / "Templates", HOME / "backups",
    HOME / "docker-data", HOME / "langfuse",
  }

  checked = 0
  drifted = []  # has CLAUDE.md but missing the fleet's universal Excellence section
  unloaded = []  # has AGENTS.md that CLAUDE.md never imports
  # The Excellence core-value section is universal (added to CLAUDE.md 2026-10-22);
  # a repo copy that predates it is stale and should be reconciled.
  for path in raw.split("\n"):
    path = path.strip()
    if not path:
      continue
    repo_dir = Path(path).parent.resolve()
    skip = any(str(repo_dir).startswith(str(excl)) for excl in EXCLUDED)
    if skip or repo_dir == FLEET_REPO:
      continue
    # Only repos that are active (have commits) matter — skip empty repos.
    git_log = run_bg(["git", "-C", str(repo_dir), "log", "-1", "--oneline"])
    if not git_log:
      continue
    repo_claude = repo_dir / "CLAUDE.md"
    if not repo_claude.is_file():
      continue  # no CLAUDE.md: Claude is not set up in this repo
    checked += 1
    loaded = _claude_md_loaded(repo_claude)
    # Exact fleet section heading, not the bare word: a project that adapts the
    # message but keeps the heading is current; a copy that pre-dates the
    # section (or renames it) is stale. (tightened per deepseek-v4-pro ADV-0-1)
    if "## Excellence — Core Value, Every Action" not in "\n".join(t for _, t in loaded):
      drifted.append(repo_dir.name)
    # Claude Code reads only CLAUDE.md: a repo's AGENTS.md (its commands, stack,
    # layout) reaches Claude only through an `@AGENTS.md` import. (Luke 2026-12-26)
    repo_agents = repo_dir / "AGENTS.md"
    if repo_agents.is_file() and repo_agents.resolve() not in {p for p, _ in loaded}:
      unloaded.append(repo_dir.name)

  if checked == 0:
    return

  problems, fixes = [], []
  if drifted:
    problems.append(
        f"{len(drifted)} dev repo(s) have a stale CLAUDE.md missing the fleet's "
        "Excellence core-value section: " + ", ".join(drifted[:6]))
    fixes.append(
        "REQUIRED: reconcile ~/steadfaste-fleet/CLAUDE.md into each repo (merge the "
        "Excellence — Core Value, Every Action section). This is a WARN — repo "
        "CLAUDE.md is project-adapted, never auto-overwritten.")
  if unloaded:
    problems.append(
        f"{len(unloaded)} dev repo(s) have an AGENTS.md their CLAUDE.md never loads, "
        "so Claude runs without the project's own instructions: " + ", ".join(unloaded[:6]))
    fixes.append(
        "REQUIRED: add a line `@AGENTS.md` to each repo's CLAUDE.md (outside code "
        "blocks), through a governed change in that repo.")

  if problems:
    res.add("CLAUDE.md (dev repos)", "WARN", "; ".join(problems), " ".join(fixes))
  else:
    res.add("CLAUDE.md (dev repos)", "PASS",
        f"all {checked} dev repo(s) with a CLAUDE.md are current and load their AGENTS.md")


def check_restart_pending(res):
  """Warn when Hermes was updated but the daemon has not been restarted.

  hermes update replaces source files but the running daemon keeps stale
  modules until a real restart (O1-S1b: scheduler.py patched on disk at
  22:23, daemon from 16:52 still wrote audit without the cache split).
  Surface the marker instead of silently running stale code.
  (Extracted from the removed check_soul_sync — SOUL.md is Hermes-owned
  and the fleet no longer manages it; this signal is unrelated and stays.)
  """
  marker = FLEET_DEPLOY_HOME / "state" / "restart-pending"
  try:
    if marker.exists() and "updated:" in marker.read_text(encoding="utf-8", errors="replace"):
      res.add("Restart pending", "WARN",
          "Hermes updated but the daemon has not been restarted — running stale code",
          f"Run from a separate shell: hermes gateway restart  (or remove {marker} after restart)")
  except OSError:
    return


# ── agent-learning-collector health ─────────────────────────────────────────
# The collector (`agent-learning-collector.py`, runs as a no_agent cron every
# 6h) is the fleet's lesson pipeline: it reads skills, brain/lessons, session
# stats, and sends a Learning Report to the orchestrator inbox via PGMQ. Its
# `last_run` epoch advances ONLY on a successful send — a cron that fires but
# silently fails (auth 401, network error, a swallowed subprocess rc) leaves
# the state file frozen while the schedule keeps running. That is the
# 2026-11-19 blind window: five days of the cron wrapper recording "silent",
# the collector writing nothing, and the fleet receiving zero new learning
# reports — discovered only after the fact, in a pitfall paragraph.
#
# The signal is the state file's `last_run` vs now. Thresholds are anchored to
# the documented 6h no_agent schedule, with headroom for one or two missed
# cycles before we call it a problem. `check_collector_health` is read-only;
# it never modifies the state file.
_LEARNING_COLLECTOR_MAX_AGE_FRESH_H = 24   # PASS below this
_LEARNING_COLLECTOR_MAX_AGE_WARN_H = 72    # WARN between the two, FAIL above


def check_collector_health(res: "Results", state_path: "Path | None" = None) -> None:
    """Fail when agent-learning-collector.py stops advancing its state file.

    The failure mode this catches is the SILENT one: the cron fires on
    schedule, the script exits 0, but no send ever succeeds. The state file's
    `last_run` is the only durable trace of the send — frozen state IS the
    failure signal (the collector saves state only on success, so a missing
    `last_run` advance and a missing send are the same event).

    Reads `~/.steadfaste-fleet/state/agent-learning-collector-state.json`
    (the collector's own derivation, not FLEET_DEPLOY_HOME — see
    `agent-learning-collector.py:STATE_DIR`), so the check sees the file the
    collector actually writes even on a host that overrides FLEET_DEPLOY_HOME.

    Concurrency: the collector writes the state file with a plain
    `write_text` (no tmp+rename), so a reader can observe a partial file
    mid-write. JSON parse errors and a missing `last_run` are therefore
    reported as SKIP, never FAIL — a torn read is not a real failure of the
    collector. A SKIP row is not silence: it names the reason and tells the
    reader to re-run.

    Thresholds are module constants (not env vars — there is no existing env
    contract for this, and inventing one is worse than a named constant) so
    tests can tighten them without touching the live state file. The path
    parameter exists for the same reason: the test drives a tmpdir copy, the
    live check reads the real one.
    """
    if state_path is None:
        state_path = Path.home() / ".steadfaste-fleet" / "state" / "agent-learning-collector-state.json"
    label = "Learning collector freshness"
    try:
        if not state_path.exists():
            # Not a failure of the collector — it simply has not produced a
            # state file here. Surface the reason rather than silently passing.
            res.add(label, "SKIP",
                    f"state file absent — the collector has never completed a send on this host ({state_path})",
                    "If the collector is supposed to run here, check the cron is installed and that it can reach the bus.")
            return
        raw = state_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        res.add(label, "SKIP", f"could not read state file: {type(e).__name__}: {e}",
                "Re-run the doctor; if it persists, check permissions on the state dir.")
        return

    try:
        state = json.loads(raw)
    except json.JSONDecodeError as e:
        # The collector writes non-atomically, so a torn read is possible.
        # Report as SKIP (with the parse error surfaced), not FAIL.
        res.add(label, "SKIP",
                f"state file is not valid JSON (torn read or corruption): {e}",
                "Re-run the doctor. If this repeats, the collector's write path needs tmp+rename.")
        return

    last_run = state.get("last_run") if isinstance(state, dict) else None
    if not isinstance(last_run, (int, float)):
        res.add(label, "SKIP",
                f"state file has no numeric 'last_run' (found: {type(last_run).__name__})",
                "Re-run the collector once to write a fresh state file.")
        return

    age_h = (time.time() - float(last_run)) / 3600.0
    if age_h < 0:
        # Clock skew (NTP correction, host resume) — not a collector failure.
        res.add(label, "SKIP",
                f"last_run is {-age_h:.1f}h in the future — clock skew, not a collector failure",
                "Check NTP / system clock; re-run the doctor after it settles.")
        return

    readable = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(float(last_run)))
    if age_h <= _LEARNING_COLLECTOR_MAX_AGE_FRESH_H:
        res.add(label, "PASS",
                f"last successful send {age_h:.1f}h ago ({readable}); "
                f"threshold is {_LEARNING_COLLECTOR_MAX_AGE_FRESH_H}h for a 6h no_agent cron.")
    elif age_h <= _LEARNING_COLLECTOR_MAX_AGE_WARN_H:
        res.add(label, "WARN",
                f"last successful send {age_h:.1f}h ago ({readable}) — past the {_LEARNING_COLLECTOR_MAX_AGE_FRESH_H}h "
                f"fresh threshold but under the {_LEARNING_COLLECTOR_MAX_AGE_WARN_H}h failure threshold; "
                "likely a few missed cycles.",
                f"Run the collector by hand and watch the rc: `python3 ~/.steadfaste-fleet/scripts/agent-learning-collector.py`. "
                "If it 401s, the auth path is broken — see the 2026-11-19 pitfall in the orch-skill-lifecycle skill.")
    else:
        res.add(label, "FAIL",
                f"last successful send {age_h:.1f}h ago ({readable}) — over the {_LEARNING_COLLECTOR_MAX_AGE_WARN_H}h "
                "failure threshold. This is the blind-window failure mode: the cron is firing but no send is succeeding.",
                f"Run the collector by hand and check the rc: `python3 ~/.steadfaste-fleet/scripts/agent-learning-collector.py`. "
                "The skill `orch-skill-lifecycle` documents the 2026-11-19 auth-bug diagnosis tell (state file mtime frozen while the timer is active).")


def check_user_template(res):
  """Check live USER.md aligns with the fleet template's purpose.

  USER.md (~/.hermes/memories/USER.md) is Hermes-owned and personalizes by
  design — it is NEVER auto-overwritten and NEVER content-compared to the
  seed (that would FAIL on every healthy personalized copy). What an agent
  CAN act on is a template change: when docs/templates/USER.seed.md is newer
  than the live file, the template changed and the agent should review theirs.
  Warn-only; the fix is a manual review of the new template, not a copy.
  """
  template = FLEET_REPO / "docs" / "templates" / "USER.seed.md"
  live = Path.home() / ".hermes" / "memories" / "USER.md"
  if not template.exists():
    res.add("USER.md template", "INFO", "template not found at docs/templates/USER.seed.md",
        "REQUIRED: verify repo is up to date")
    return
  if not live.exists():
    # No live USER.md yet — nothing to reconcile; Hermes creates it on first
    # memory write from the user profile, not from this template.
    return
  try:
    template_newer = template.stat().st_mtime > live.stat().st_mtime
  except OSError:
    res.add("USER.md template", "INFO", "could not stat live USER.md or template")
    return
  if template_newer:
    res.add("USER.md template (~/.hermes)", "WARN",
        "USER.md template changed — review your live copy",
        "REQUIRED: diff ~/steadfaste-fleet/docs/templates/USER.seed.md ~/.hermes/memories/USER.md "
        "and merge relevant guidance. USER.md is Hermes-owned and never auto-overwritten; "
        "engineering standards (excellence, testing) now live in AGENTS.md.")
  else:
    res.add("USER.md template (~/.hermes)", "PASS")


def check_skills(res):
  """2. Skills manifest: skills.yaml exists, valid YAML, has required always skills."""
  skills_yaml = FLEET_DEPLOY_HOME / "skills.yaml"
  template_yaml = FLEET_REPO / "skills.yaml"

  if not skills_yaml.exists():
    res.add("Skills manifest", "FAIL", f"Not found at {skills_yaml}",
        "Run: cp skills.yaml ~/.steadfaste-fleet/skills.yaml")
    return

  try:
    import yaml
    with open(skills_yaml) as f:
      data = yaml.safe_load(f)
  except ImportError:
    content = skills_yaml.read_text()
    if "always:" not in content or "on_task:" not in content:
      res.add("Skills manifest", "FAIL", "Missing 'always' or 'on_task' sections",
          f"Compare with template: {template_yaml}")
      return
    res.add("Skills manifest (basic)", "PASS", f"found at {skills_yaml}")
    return
  except (yaml.YAMLError, OSError) as e:
    res.add("Skills manifest", "FAIL", f"YAML parse error: {e}",
        f"Check syntax: python3 -c \"import yaml; yaml.safe_load(open('{skills_yaml}'))\"")
    return

  if not isinstance(data, dict):
    res.add("Skills manifest", "FAIL", "Root is not a mapping",
        "Check YAML structure has 'always:' at root")
    return

  always = data.get("always", [])
  on_task = data.get("on_task", {})

  # SINGLE SOURCE OF TRUTH (2026-11-06): `required` DERIVES from the CANONICAL
  # repo template's `always:` names (the same source the enforcer's
  # _REQUIRED_SKILLS derives from). No independent hardcoded N-list, so the
  # always-count cannot drift between the manifest, the enforcer and the doctor
  # (the 7-vs-8 root cause).
  template_data = None
  if template_yaml.exists():
    try:
      with open(template_yaml) as f:
        template_data = yaml.safe_load(f)
    except (yaml.YAMLError, OSError):
      template_data = None
  tpl_always = ((template_data or {}).get("always", [])
                if isinstance(template_data, dict) else [])
  required = [s.get("name") if isinstance(s, dict) else s for s in tpl_always]
  required = [r for r in required if isinstance(r, str) and r]
  if not required:
    res.add("Skills manifest: always", "FAIL",
        "Cannot derive required set from template",
        f"Add an always: section to {template_yaml}")
    return
  always_names = {s.get("name") if isinstance(s, dict) else s for s in (always or [])}
  missing = [r for r in required if r not in always_names]

  if missing:
    res.add("Skills manifest: always", "FAIL",
        f"Missing required skills: {', '.join(missing)}",
        f"Add to always section: cp {template_yaml} {skills_yaml}")
  else:
    res.add("Skills manifest: always", "PASS", f"all {len(required)} required skills present")

  expected_on_task = {"debug", "review", "planning", "enterprise"}
  on_task_keys = set(on_task.keys()) if isinstance(on_task, dict) else set()
  missing_on = expected_on_task - on_task_keys
  if missing_on:
    res.add("Skills manifest: on_task", "WARN",
        f"Missing classifications: {', '.join(sorted(missing_on))}",
        f"Add on_task entries for these agent-flow patterns")
  else:
    res.add("Skills manifest: on_task", "PASS", "covers debug, review, planning, enterprise")

  if template_yaml.exists() and skills_yaml.exists():
    tmpl_mtime = template_yaml.stat().st_mtime
    skills_mtime = skills_yaml.stat().st_mtime
    if tmpl_mtime > skills_mtime + 1:
      res.add("Skills manifest: template", "WARN",
          "Template is newer than deployed manifest",
          f"Run: cp {template_yaml} {skills_yaml}")

  all_skill_names = set(always_names)
  if isinstance(on_task, dict):
    for skills_list in on_task.values():
      for s in skills_list:
        if isinstance(s, dict):
          all_skill_names.add(s.get("name", ""))
        elif isinstance(s, str):
          all_skill_names.add(s)
  all_skill_names.discard("")

  missing_skills = []
  skills_dir = HERMES_HOME / "skills"
  for name in sorted(all_skill_names):
    # Check flat path first, then search within category subdirectories
    skill_path = skills_dir / name
    if skill_path.exists():
      continue
    # Search category subdirectories: skills/*/<name>/
    found = False
    if skills_dir.is_dir():
      for cat_dir in skills_dir.iterdir():
        if cat_dir.is_dir() and (cat_dir / name).is_dir():
          found = True
          break
    if found:
      continue
    # Check repo skills with category subdirectory search
    repo_skills = FLEET_REPO / "skills"
    found_repo = False
    if repo_skills.is_dir():
      for cat_dir in repo_skills.iterdir():
        if cat_dir.is_dir() and (cat_dir / name).is_dir():
          found_repo = True
          break
    if not found_repo:
      # Also check flat path in repo as fallback
      if (repo_skills / name).is_dir():
        found_repo = True
    if not found_repo:
      missing_skills.append(name)

  if missing_skills:
    res.add("Skills manifest: disk check", "WARN",
        f"{len(missing_skills)} skill(s) listed but not found on disk: {', '.join(missing_skills[:5])}",
        f"Run: hermes skills update or check ~/.hermes/skills/")
  else:
    res.add("Skills manifest: disk check", "PASS",
        f"all {len(all_skill_names)} skills found on disk")


# Stale bus-target tokens that must never appear in live cron prompts.
# Source edits to install scripts do NOT rewrite existing cron jobs — a job
# created before a rename keeps its old prompt until updated via
# cronjob action=update. This check makes that drift visible (2026-08-04:
# orch-skill-lifecycle prompt still read inbox_moses after the fleet moved
# to inbox_orchestrator).
STALE_CRON_PROMPT_PATTERNS = [
  (r"contact-moses", "renamed to contact-orchestrator.sh"),
  (r"inbox_moses", "agents send to inbox_orchestrator (role matrix: private repo steadfaste-fleet-private/docs/bus-architecture.md)"),
  (r"send to Moses", "agents send to the orchestrator inbox"),
  (r"message Moses", "agents message the orchestrator"),
  (r"reach Moses", "agents reach the orchestrator"),
]

def _check_cron_prompt_stale_refs(res, registered):
  """Warn when a live cron prompt references a stale bus target.

  Install-script source fixes do NOT propagate to existing jobs: create_cron
  skips jobs that already exist, so a prompt changed in install-crons.sh /
  install-orch-crons.sh never reaches the running job. Prompts must be
  updated via cronjob action=update (CLI: hermes cron edit <id> --prompt ...).
  """
  import re as _re
  hits = []
  for name, job in sorted(registered.items()):
    if not isinstance(job, dict):
      continue
    prompt = job.get("prompt") or ""
    if not prompt:
      continue
    for pattern, hint in STALE_CRON_PROMPT_PATTERNS:
      if _re.search(pattern, prompt, _re.IGNORECASE):
        hits.append(f"{name}: '{pattern}' ({hint})")
  if hits:
    res.add("Cron prompt stale refs", "WARN",
        f"{len(hits)} job(s) reference old bus targets: " + "; ".join(hits[:6]),
        "Update the live job: cronjob action=update job_id=<id> prompt=... "
        "(CLI: hermes cron edit <id> --prompt ...). Source-only fixes don't "
        "propagate to existing jobs.")
  else:
    res.add("Cron prompt stale refs", "PASS",
        "no stale bus-target references in live cron prompts")


CHANGED_SCRIPT_WINDOW_DAYS = 7

def _changed_scripts_from_git_log(out: str) -> dict:
  """Map basename -> latest commit-ts for ops/scripts files, from ONE git log run.

  Consumes `git log --since=... --name-only --pretty=format:%ct -- ops/scripts/`.
  Each commit is headed by its Unix timestamp (all-digits); the lines after it
  until the next timestamp are the files that commit touched. Commits are
  newest-first, so the first stamp seen for a file is its LATEST commit time
  (setdefault keeps it; a later, older commit listing the same file is ignored).
  Only .py/.sh files inside a directory (the line contains '/') are kept —
  matching the old per-file filter exactly. Blank lines between commits are
  skipped. A bare all-digit LINE is a timestamp (a real file path always has
  '/' and a non-empty extension), which is why a dir-less digit-only name is
  not representable — the same limitation the old parser had.
  """
  changed: dict = {}
  cur_ts = None
  for line in out.splitlines():
    line = line.strip()
    if not line:
      continue
    if line.isdigit():
      cur_ts = int(line)
      continue
    if cur_ts is not None and (line.endswith(".py") or line.endswith(".sh")) and "/" in line:
      base = line.rsplit("/", 1)[-1]
      changed.setdefault(base, cur_ts)
  return changed


def _check_changed_script_execution(res):
  """Warn when an ops/scripts file changed in the repo but its cron job on
  THIS host has not run since the change (the dogfooding guard).

  A source change is not done until the DEPLOYED copy has been exercised
  through its real invocation. For cron scripts that means the cron
  scheduler's last_run_at must be AFTER the script's last commit. Running
  the script manually (python3/bash) does NOT update the scheduler's
  last_status, and a source-only fix never reaches the running job until
  fleet-update.sh deploys it — so the correct dogfood sequence is:
    bash fleet-update.sh          # deploy
    cronjob action='run' job_id=<id>   # run through the scheduler

  Added 2026-08-04 after the inbox_moses→inbox_orchestrator rename shipped
  with changed worker scripts that were syntax-checked but never executed.
  """
  import datetime as _dt
  import subprocess as _sp
  changed = {}
  try:
    repo = str(FLEET_REPO)
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=CHANGED_SCRIPT_WINDOW_DAYS)
    # ONE git invocation instead of a subprocess per changed file. A 30-day
    # window of ops/scripts churn is hundreds of files; the old per-file
    # `git log -1 --format=%ct -- <file>` spawned ~360 git processes (~13s).
    # `--pretty=format:%ct` heads each commit and `--name-only` lists its
    # files; commits come newest-first, so the first stamp seen for a file is
    # its latest commit time.
    out = _sp.run(
        ["git", "-C", repo, "log", f"--since={since.isoformat()}",
         "--name-only", "--pretty=format:%ct", "--", "ops/scripts/"],
        capture_output=True, text=True, timeout=30).stdout
  except Exception as e:
    res.add("Script run evidence", "SKIP", f"git scan failed: {e}")
    return

  changed = _changed_scripts_from_git_log(out)

  if not changed:
    res.add("Script run evidence", "PASS",
        f"no ops/scripts changes in the last {CHANGED_SCRIPT_WINDOW_DAYS} days")
    return

  try:
    data = json.loads(JOBS_FILE.read_text())
  except Exception:
    data = {}
  jobs = data.get("jobs", []) if isinstance(data, dict) else data
  by_script = {}
  for j in jobs:
    if not isinstance(j, dict):
      continue
    if not j.get("enabled", True):
      continue  # paused jobs never run — frozen last_run_at must not flag run-evidence
    s = (j.get("script") or "").rsplit("/", 1)[-1]
    if s:
      by_script.setdefault(s, []).append((j.get("name"), j.get("last_run_at")))

  unrun = []
  unparseable = []
  for base, commit_ts in changed.items():
    if base not in by_script:
      continue  # not a cron script on this host — out of scope
    latest = None
    for name, lr in by_script[base]:
      if not lr:
        continue
      try:
        t = _dt.datetime.fromisoformat(lr.replace("Z", "+00:00"))
        if latest is None or t > latest[1]:
          latest = (name, t)
      except ValueError:
        unparseable.append(f"{base} ({name}: {lr!r})")
    if latest is None or latest[1].timestamp() < commit_ts:
      unrun.append(f"{base} (cron: {latest[0] if latest else 'never ran'})")

  if unparseable:
    res.add("Script run evidence", "WARN",
        f"{len(unparseable)} cron last_run_at value(s) unparseable (cannot verify run evidence): "
        + "; ".join(unparseable[:5]),
        "Fix the malformed last_run_at in the cron jobs file — a check that cannot verify must warn, not silently skip")

  if unrun:
    res.add("Script run evidence", "WARN",
        f"{len(unrun)} changed script(s) not run through the scheduler since the change: " + "; ".join(unrun[:5]),
        "Dogfood: bash fleet-update.sh (deploy), then cronjob action='run' job_id=<id>. "
        "Manual python3/bash runs don't update the scheduler's last_status.")
  else:
    res.add("Script run evidence", "PASS",
        f"all {len(changed)} changed script(s) have run through the scheduler since their change")


def _bridge_owned_jobs() -> set:
    """Cron names owned by the standalone fleet cron bridge, not by Hermes.

    The S2a migration hosts eligible simple no_agent jobs on user-scope
    systemd timers (`fleet-bridge-<name>.timer`) and REMOVES the Hermes entry
    so exactly one scheduler owns each job. Those names must therefore be
    excluded from the Hermes "expected crons" comparison, or every migrated
    job reports as missing.

    The marker is systemd's own enable symlink in `timers.target.wants/`:
    filesystem-only, so it works from a cron/doctor context with no DBus
    session. A DISABLED unit — a job deliberately paused for a reason, e.g.
    bible-reading or hermes-update — is absent from wants/, so that job is
    correctly still expected in Hermes.

    macOS (launchd bridge, cycle 10482): launchd loads every plist in
    ~/Library/LaunchAgents/ at login, so a plist present WITHOUT a Disabled
    key means the bridge owns the job; Disabled=true is paused-for-a-reason
    and still expected in Hermes. Filesystem-only, stdlib plistlib — no
    launchctl session needed.
    """
    if platform.system() == "Darwin":
        agents = Path.home() / "Library" / "LaunchAgents"
        if not agents.is_dir():
            return set()
        prefix, suffix = "com.fleet-bridge-", ".plist"
        out = set()
        try:
            import plistlib
            for p in agents.glob(f"{prefix}*.plist"):
                n = p.name
                if not (n.startswith(prefix) and n.endswith(suffix)):
                    continue
                try:
                    pl = plistlib.loads(p.read_bytes())
                except (OSError, plistlib.InvalidFileException):
                    continue  # unreadable = cannot prove ownership
                if pl.get("Disabled") is not True:
                    out.add(n[len(prefix):-len(suffix)])
        except OSError:
            return set()
        return out

    wants = Path.home() / ".config" / "systemd" / "user" / "timers.target.wants"
    if not wants.is_dir():
        return set()
    prefix, suffix = "fleet-bridge-", ".timer"
    out = set()
    try:
        for p in wants.glob("fleet-bridge-*.timer"):
            n = p.name
            if n.startswith(prefix) and n.endswith(suffix):
                out.add(n[len(prefix):-len(suffix)])
    except OSError:
        return set()
    return out


def check_crons(res):
  """2. Cron audit: all expected crons registered, workdirs valid, run status, extra crons."""
  if not JOBS_FILE.exists():
    res.add("Crons file", "FAIL", f"Not found at {JOBS_FILE}", "Run: bash install-crons.sh")
    return

  try:
    data = json.loads(JOBS_FILE.read_text())
  except (json.JSONDecodeError, OSError) as e:
    res.add("Crons file", "FAIL", f"Parse error: {e}", "Check ~/.hermes/cron/jobs.json")
    return

  jobs = data.get("jobs", []) if isinstance(data, dict) else data
  registered = {j.get("name"): j for j in jobs if isinstance(j, dict) and j.get("name")}

  _check_cron_prompt_stale_refs(res, registered)
  _check_changed_script_execution(res)

  expected_crons = parse_expected_crons()
  if not expected_crons:
    res.add("Crons registry", "WARN", "Could not parse install-crons.sh",
        "Check ops/scripts/install-crons.sh exists")
    expected_crons = list(registered.keys())

  # Bridge-owned jobs are hosted on systemd user timers and REMOVED from
  # Hermes (one owner only), so they must not be expected here — otherwise
  # every migrated job reports as "missing". See _bridge_owned_jobs().
  _bridged = _bridge_owned_jobs()
  if _bridged:
    expected_crons = [n for n in expected_crons if n not in _bridged]

  missing = []
  bad_workdir = []
  stale = []
  for name in expected_crons:
    job = registered.get(name)
    if not job:
      missing.append(name)
      continue
    wd = job.get("workdir", "")
    if wd and not os.path.isabs(wd):
      bad_workdir.append((name, wd))
    last_status = job.get("last_status", "")
    if last_status and last_status != "ok":
      stale.append((name, last_status))

  if not missing and not bad_workdir and not stale:
    res.add("Crons registered", "PASS", f"all {len(expected_crons)} expected crons present and healthy")
  else:
    if missing:
      res.add("Crons missing", "FAIL", f"{len(missing)} missing: {', '.join(missing)}",
          "Run: bash install-crons.sh --force")
    if bad_workdir:
      for name, wd in bad_workdir[:3]:
        res.add(f"Cron workdir ({name})", "FAIL", f"not absolute: '{wd}'",
            f"Re-create cron with absolute path")
    if stale:
      for name, st in stale[:3]:
        res.add(f"Cron status ({name})", "WARN", f"last run: {st}",
            f"Check: cronjob action='list' → find job_id, then hermes cron runs <job_id> --limit 5; "
            f"'idle for Ns' TimeoutError = LLM cron inactivity timeout (HERMES_CRON_TIMEOUT), "
            f"see docs/cron-job-recipes.md §LLM cron inactivity timeout")
      if len(stale) > 3:
        res.add(f"Cron status ({len(stale)} total)", "WARN", "unhealthy crons",
            "Inspect and re-create unhealthy crons")

  orphan_crons = []
  for name, job in registered.items():
    if name in _bridged:
      continue  # owned by the fleet cron bridge (systemd timer), not by Hermes
    if name not in expected_crons:
      if name.startswith("local-"):
        continue # local-* crons silently excluded
      if not any(name.startswith(p) for p in ["orch-", "agent-", "system-"]):
        continue
      orphan_crons.append(name)
  if orphan_crons:
    res.add(f"Orphan crons: {len(orphan_crons)}", "INFO",
        f"Not in expected list: {', '.join(orphan_crons[:5])}",
        "Rename to local-<name> to opt a cron out of doctor checks")
  else:
    res.add("Crons: orphans", "PASS", "no unexpected crons found")

  expected_set = set(expected_crons)
  extra = [str(n) for n in registered if n not in expected_set
           if not str(n).startswith("local-") and n not in _bridged]
  if extra:
    display = sorted(extra)
    if len(display) <= 5:
      for name in display:
        suggestion = find_similar_name(name, expected_set)
        status = "WARN" if suggestion else "INFO"
        detail = f"did you mean '{suggestion}'?" if suggestion else "not part of Steadfaste Fleet"
        res.add(f"Extra cron ({name})", status, detail)
    else:
      near_misses = [(n, find_similar_name(n, expected_set)) for n in display[:10]]
      warnings = [(n, s) for n, s in near_misses if s]
      for name, suggestion in warnings[:3]:
        res.add(f"Extra cron ({name})", "WARN", f"did you mean '{suggestion}'?")
      info_total = len(extra) - len(warnings)
      if info_total > 0:
        res.add("Extra crons", "INFO",
            f"{info_total} cron(s) not part of system — benign user/workday crons (e.g. {', '.join(display[:3])}...)")

  orch_crons_list = parse_orch_crons()
  if _bridged:
    orch_crons_list = [n for n in orch_crons_list if n not in _bridged]
  is_orch = AGENT_ROLE == "orchestrator"
  _orch_hostname = run_bg(["hostname", "-s"]).strip() or "unknown"
  if orch_crons_list:
    missing_orch = [n for n in orch_crons_list if n not in registered]
    if is_orch and missing_orch:
      res.add("Orch crons missing", "FAIL",
          f"orchestrator host '{_orch_hostname}' missing {len(missing_orch)}: {', '.join(missing_orch)}",
          "Run: bash install-orch-crons.sh --force")
    elif is_orch and not missing_orch:
      res.add("Orch crons", "PASS",
          f"all {len(orch_crons_list)} orchestrator crons present (host: {_orch_hostname})")
    elif not is_orch and not missing_orch:
      res.add("Orch crons on non-orch", "WARN",
          f"{len(orch_crons_list)} orchestrator crons exist on non-orch host '{_orch_hostname}'",
          "Run: bash install-orch-crons.sh --uninstall")

  res.add("Crons total", "PASS" if len(registered) > 0 else "WARN", f"{len(registered)} jobs registered")

  _check_manifest_drift(res)


def _load_cron_manifest_mod():
  """Import cron_manifest.py: the deployed copy first (the runtime artifact),
  then the repo. Raises when neither imports."""
  import importlib.util
  # Prefer the deployed copy so the doctor checks the runtime artifact,
  # not just the repo source; fall back to the repo.
  _manifest_candidates = [
      Path(__file__).resolve().parent / "cron_manifest.py",           # scripts/fleet_doctor/
      Path(__file__).resolve().parent.parent / "manage" / "cron_manifest.py",  # scripts/manage/
      FLEET_REPO / "ops" / "scripts" / "manage" / "cron_manifest.py",
  ]
  _spec = None
  for _cand in _manifest_candidates:
      if _cand.exists():
          _spec = importlib.util.spec_from_file_location("cron_manifest", _cand)
          if _spec is not None and _spec.loader is not None:
              break
  if _spec is None or _spec.loader is None:
    raise ImportError("cron_manifest.py not found in deployed or repo location")
  _mod = importlib.util.module_from_spec(_spec)
  _spec.loader.exec_module(_mod)
  return _mod


def _check_manifest_drift(res):
  """2b. Manifest drift: every in-scope cron must match cron-manifest.yaml across ALL fields.

  The manifest (ops/install/cron-manifest.yaml) is the canonical source of
  truth — name, schedule (base + per-host stagger), script, prompt, skill,
  deliver, workdir, no_agent, model, provider. Any field mismatch on a cron
  whose scope applies to this host is a FAIL with the expected value, so
  agents know exactly what to fix. Run it through the capability resolver —
  cron_manifest.py parses YAML, and the PATH python3 cannot import yaml:
    bash ~/.steadfaste-fleet/scripts/lib/python-with-module.sh yaml ~/steadfaste-fleet/ops/scripts/manage/cron_manifest.py --repair
  """
  try:
    _mod = _load_cron_manifest_mod()
  except Exception as _e:
    res.add("Cron manifest drift", "WARN",
        f"could not load manifest module: {_e}",
        "Check ops/scripts/manage/cron_manifest.py exists and imports cleanly")
    return

  try:
    drifted, missing, orphans = _mod.check_drift()
  except Exception as _e:
    res.add("Cron manifest drift", "WARN", f"manifest check failed: {_e}",
        "Run: bash ~/.steadfaste-fleet/scripts/lib/python-with-module.sh yaml ~/steadfaste-fleet/ops/scripts/manage/cron_manifest.py --check")
    return

  if not drifted and not missing:
    res.add("Cron manifest drift", "PASS",
        f"all in-scope crons match manifest ({len(_mod.load_manifest())} declared)")
  else:
    for d in drifted[:5]:
      res.add(f"Cron manifest drift ({d['name']})", "FAIL",
          "; ".join(d["diffs"]),
          "Run: bash ~/.steadfaste-fleet/scripts/lib/python-with-module.sh yaml ~/steadfaste-fleet/ops/scripts/manage/cron_manifest.py --repair")
    if len(drifted) > 5:
      res.add(f"Cron manifest drift ({len(drifted)} total)", "FAIL",
          f"{len(drifted)} crons drifted from manifest",
          "Run: bash ~/.steadfaste-fleet/scripts/lib/python-with-module.sh yaml ~/steadfaste-fleet/ops/scripts/manage/cron_manifest.py --repair")
    for m in missing[:3]:
      res.add(f"Cron manifest missing ({m.get('name')})", "FAIL",
          "declared in manifest, absent from live jobs",
          "Run: bash ~/.steadfaste-fleet/scripts/lib/python-with-module.sh yaml ~/steadfaste-fleet/ops/scripts/manage/cron_manifest.py --repair")


def _bridge_unit_names() -> set:
    """Cron names that have a bridge unit file, in ANY state (enabled or not).

    Distinct from `_bridge_owned_jobs()` (which is enabled-only): a job the
    migration deliberately left alone still gets a DISABLED unit (or a
    Disabled=true plist), so a unit file in any state means the job was
    *considered* by the migration. Only a job with no unit file at all is a
    migration gap.

    systemd: `~/.config/systemd/user/fleet-bridge-*.timer` files.
    macOS launchd: `~/Library/LaunchAgents/com.fleet-bridge-*.plist` files.
    """
    if platform.system() == "Darwin":
        agents = Path.home() / "Library" / "LaunchAgents"
        prefix, suffix = "com.fleet-bridge-", ".plist"
        out = set()
        try:
            if agents.is_dir():
                for p in agents.glob(f"{prefix}*.plist"):
                    n = p.name
                    if n.startswith(prefix) and n.endswith(suffix):
                        out.add(n[len(prefix):-len(suffix)])
        except OSError:
            return set()
        return out

    units = Path.home() / ".config" / "systemd" / "user"
    prefix, suffix = "fleet-bridge-", ".timer"
    out = set()
    try:
        for p in units.glob("fleet-bridge-*.timer"):
            n = p.name
            if n.startswith(prefix) and n.endswith(suffix):
                out.add(n[len(prefix):-len(suffix)])
    except OSError:
        return set()
    return out


def _check_manifest_bridge_coverage(res, hermes_jobs) -> None:
    """Is every in-scope, bridge-eligible MANIFEST cron scheduled somewhere?

    The fleet bridge is generated from ops/install/cron-manifest.yaml on every
    host (fleet-update, cycle 12124), with or without Hermes. A job that is
    eligible here but has no bridge unit AND no Hermes row runs nowhere: WARN.
    A job whose only home is a PAUSED Hermes row also runs nowhere; that may
    be an intentional pause, so it is reported as INFO with the names.
    Enabled Hermes rows are the migration check's business, not this one."""
    try:
        mod = _load_cron_manifest_mod()
        crons = mod.load_manifest()
    except Exception as e:
        res.add("Fleet cron coverage", "WARN",
            f"COULD NOT VERIFY: cannot read the cron manifest: {e}",
            "Run the doctor with the fleet venv python (it has PyYAML)")
        return
    rows = {}
    for j in hermes_jobs or []:
        if isinstance(j, dict) and j.get("name"):
            rows[j["name"]] = bool(j.get("enabled", True))
    have_unit = _bridge_unit_names()
    unscheduled, paused_nowhere = [], []
    for c in crons:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        name = c["name"]
        if not (c.get("no_agent") and c.get("script")):
            continue
        if c.get("context_from") or c.get("continuity") or c.get("model"):
            continue
        try:
            if not mod.is_in_scope(c):
                continue
        except Exception:
            continue
        req = c.get("requires") or []
        if isinstance(req, list) and any(not shutil.which(str(r)) for r in req):
            continue
        if name in have_unit:
            continue
        if name in rows:
            if not rows[name]:
                paused_nowhere.append(name)
            continue
        unscheduled.append(name)
    if unscheduled:
        res.add(f"Fleet cron coverage ({len(unscheduled)})", "WARN",
            f"{len(unscheduled)} in-scope manifest cron(s) scheduled nowhere (no bridge "
            f"unit, no Hermes row): {', '.join(sorted(unscheduled)[:5])}"
            + (" …" if len(unscheduled) > 5 else ""),
            "Run fleet-update.sh, or: fleet-bus-bridge-generate.py --from-manifest --activate"
            + (" --launchd" if platform.system() == "Darwin" else ""))
    else:
        res.add("Fleet cron coverage", "PASS",
            "every in-scope eligible manifest cron has a bridge unit or a Hermes row")
    if paused_nowhere:
        res.add(f"Fleet cron paused on Hermes ({len(paused_nowhere)})", "INFO",
            "paused Hermes row and no bridge unit — runs nowhere: "
            + ", ".join(sorted(paused_nowhere)),
            "Intentional pause: nothing to do. Otherwise remove the Hermes row "
            "(hermes cron remove) and re-run fleet-update.sh to bridge it")


def check_cron_bridge_migration(res) -> None:
    """Have this host's eligible no_agent crons been migrated to the fleet bridge?

    S2a moves simple no_agent jobs off the Hermes `cronjob` scheduler onto
    systemd user timers, so they fire whether or not the gateway is alive. A
    host that has not migrated still works while the gateway is up — but it
    silently loses every no_agent job when the gateway restarts or is down,
    which is the exact coupling S2a removes. Hence a WARN with the runbook
    rather than a FAIL (nothing is broken, something is un-migrated).

    Eligibility mirrors the bridge generator's `job_is_simple()`: `no_agent` +
    a script, no chaining (`context_from`/`continuity`), no model pin. Those
    are precisely the jobs the generator can host; anything else stays on the
    Hermes scheduler by design and is not reported.

    A job the migration deliberately left alone (a job paused for a reason)
    keeps a DISABLED unit, so a unit file in any state means "considered".
    Only a job with NO unit file at all is reported as a gap.
    """
    if platform.system() not in ("Linux", "Darwin"):
        res.add("Cron bridge", "INFO",
            f"not applicable on {platform.system()} — the fleet cron bridge "
            f"is systemd-based (Linux) or launchd-based (macOS)")
        return
    jobs = []
    if JOBS_FILE.exists():
        try:
            data = json.loads(JOBS_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return
        jobs = data.get("jobs", []) if isinstance(data, dict) else data
    _check_manifest_bridge_coverage(res, jobs)
    if not jobs:
        return

    have_unit = _bridge_unit_names()
    pending = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = job.get("name") or ""
        if not name:
            continue
        if not (job.get("no_agent") and job.get("script")):
            continue
        if job.get("context_from") or job.get("continuity") or job.get("model"):
            continue
        if name in have_unit:
            continue
        # An enabled job with no unit was never migrated. A *paused* job with
        # no unit is simply not running and needs no bridge unit.
        if job.get("enabled"):
            pending.append(name)

    mech = "launchd plist" if platform.system() == "Darwin" else "systemd timer"
    if pending:
        res.add(f"Cron bridge migration ({len(pending)})", "WARN",
            f"{len(pending)} eligible no_agent job(s) still on the Hermes scheduler "
            f"with no bridge unit: {', '.join(sorted(pending)[:5])}"
            + (" …" if len(pending) > 5 else ""),
            "Run the per-host migration: docs/runbooks/cron-bridge-migration.md "
            f"(generate units → enable the {mech} → remove the Hermes entries). "
            "Until then these jobs stop firing whenever the gateway is down.")
    else:
        res.add("Cron bridge migration", "PASS",
            "every eligible no_agent job is either bridged or deliberately left on Hermes")


def check_bridge_unit_killmode(res) -> None:
    """A bridge unit is Type=oneshot — it must set an explicit KillMode.

    `KillMode` unset means systemd's default (`control-group`): the unit's cgroup
    is torn down the moment the tick's ExecStart exits, SIGTERMing every child
    the job deliberately detached. That is exactly how the fleet's
    UPDATE_REQUEST worker (spawned with `start_new_session=True`) died seconds
    after spawn, so NO host could be updated by the fleet's own update protocol
    and every request burned 30 minutes to a sweep timeout (measured
    2026-10-24). `KillMode=process` kills only the tick itself.

    Enabled units only: the ownership marker is
    `timers.target.wants/fleet-bridge-*.timer` (the same filesystem-only
    convention as `_bridge_owned_jobs()`, so it works from a cron context with
    no DBus session). A DISABLED unit runs nothing and cannot lose a worker.

    This is a FAIL, not a WARN: the fleet update path is broken while any
    enabled unit is in this state, and a WARN would let it regress silently.
    """
    if platform.system() == "Darwin":
        # launchd analog of KillMode=process: AbandonProcessGroup=true stops
        # launchd killing the job's remaining process group when the main
        # process exits (the UPDATE_REQUEST detached-worker kill, measured
        # 2026-10-24 on systemd). Owned plists only — a Disabled plist runs
        # nothing and cannot lose a worker. FAIL, not WARN, for the same
        # reason as the systemd side: the fleet update path depends on it.
        agents = Path.home() / "Library" / "LaunchAgents"
        if not agents.is_dir():
            return
        import plistlib
        missing = []
        for plist in sorted(agents.glob("com.fleet-bridge-*.plist")):
            try:
                pl = plistlib.loads(plist.read_bytes())
            except (OSError, plistlib.InvalidFileException):
                missing.append(f"{plist.name} (unreadable)")
                continue
            if pl.get("Disabled") is True:
                continue  # paused-for-a-reason: not owned, runs nothing
            if pl.get("AbandonProcessGroup") is not True:
                missing.append(plist.name)
        if missing:
            res.add(f"Bridge unit kill mode ({len(missing)})", "FAIL",
                f"{len(missing)} owned bridge plist(s) lack AbandonProcessGroup=true, "
                f"so launchd kills any worker the job detached when it exits: "
                f"{', '.join(missing[:5])}" + (" …" if len(missing) > 5 else ""),
                "Repair: python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py "
                "--launchd --repair")
        else:
            res.add("Bridge unit kill mode", "PASS",
                "every owned bridge plist sets AbandonProcessGroup=true")
        return
    if platform.system() != "Linux":
        res.add("Bridge unit kill mode", "INFO",
            f"not applicable on {platform.system()} — the fleet cron bridge is systemd-based")
        return
    units_dir = Path.home() / ".config" / "systemd" / "user"
    wants = units_dir / "timers.target.wants"
    if not wants.is_dir():
        return
    missing = []
    for timer in sorted(wants.glob("fleet-bridge-*.timer")):
        svc = units_dir / (timer.name[: -len(".timer")] + ".service")
        try:
            text = svc.read_text()
        except OSError:
            # Never silent: an unreadable unit is treated as unverifiable, the
            # visible direction (a "COULD NOT VERIFY" is not a PASS).
            missing.append(f"{svc.name} (unreadable)")
            continue
        if not re.search(r"(?m)^\s*KillMode\s*=", text):
            missing.append(svc.name)
    if missing:
        res.add(f"Bridge unit kill mode ({len(missing)})", "FAIL",
            f"{len(missing)} enabled bridge unit(s) leave KillMode at the default "
            f"control-group, so a tick's cgroup teardown kills any worker it "
            f"detached: {', '.join(missing[:5])}" + (" …" if len(missing) > 5 else ""),
            "Repair: python3 ~/.steadfaste-fleet/scripts/fleet-bus-bridge-generate.py "
            "--repair && systemctl --user daemon-reload")
    else:
        res.add("Bridge unit kill mode", "PASS",
            "every enabled bridge unit sets an explicit KillMode")


def check_scripts(res):
  """3. Script integrity: all scripts referenced by crons exist and match repo source."""
  if not JOBS_FILE.exists():
    return
  try:
    data = json.loads(JOBS_FILE.read_text())
  except (json.JSONDecodeError, OSError):
    return

  jobs = data.get("jobs", []) if isinstance(data, dict) else data
  script_dirs = [HERMES_HOME / "scripts", FLEET_DEPLOY_HOME / "scripts", HOME / ".local" / "bin"]
  repo_scripts = FLEET_REPO / "ops" / "scripts"
  import hashlib as _hl
  missing = []
  mismatched = []

  for job in jobs:
    if not isinstance(job, dict):
      continue
    script = job.get("script", "")
    if not script:
      continue
    found = False
    for d in script_dirs:
      deployed = d / script
      if deployed.exists():
        found = True
        # ── Content verification: compare MD5 with repo source ──
        # Repo layout is NOT flat: scripts live under ops/scripts/<subdir>/
        # (health/, manage/, agent/, install/, bus/). Look up the real source
        # by basename, preferring the closest match. (Before 2026-08-02 this
        # used repo_scripts / script directly — a flat path — so scripts in
        # subdirectories silently skipped the MD5 check and stale deployed
        # copies passed. That let the stale Jul-31 watchdog with legacy brain
        # checks survive a doctor PASS.)
        repo_source = repo_scripts / script
        if not repo_source.is_file():
          try:
            matches = sorted(repo_scripts.rglob(script))
            if matches:
              repo_source = matches[0]
          except OSError as e:
            res.add("Cron scripts", "WARN",
                f"could not search repo for {script}: {e}",
                "Fix the filesystem error so source matching can verify deployed scripts")
        if repo_source.is_file():
          try:
            # Strip SOURCE header from deployed copy (fleet-update.sh adds it;
            # since 2026-08-02 the header sits BELOW the shebang)
            _raw = deployed.read_bytes()
            _text = _raw.decode("utf-8", errors="surrogateescape")
            _lines = _text.splitlines(keepends=True)
            # New layout: shebang line 0, header lines 1-3 → keep shebang, drop header
            if len(_lines) >= 4 and _lines[0].startswith("#!") and _lines[1].startswith("# SOURCE:") and "Do NOT edit" in _lines[2]:
              _content = "".join([_lines[0]] + _lines[4:])
            # Legacy layout: header lines 0-2, content (incl. shebang) from line 3
            elif len(_lines) >= 3 and _lines[0].startswith("# SOURCE:") and "Do NOT edit" in _lines[1]:
              _content = "".join(_lines[3:])
            else:
              _content = _text
            dep_md5 = _hl.md5(_content.encode("utf-8", errors="surrogateescape")).hexdigest()
            src_md5 = _hl.md5(repo_source.read_bytes()).hexdigest()
            if dep_md5 != src_md5:
              mismatched.append((job.get("name", "?"), script, deployed))
          except (OSError, PermissionError) as e:
            res.add("Script integrity", "WARN",
                f"cannot verify {script}: {type(e).__name__}: {e}",
                "Fix permissions so script-content verification covers every cron script")
        break
    if not found and Path(script).is_absolute() and Path(script).exists():
      found = True
    if not found:
      missing.append((job.get("name", "?"), script))

  if not missing and not mismatched:
    res.add("Script integrity", "PASS", "all cron scripts found and match repo source")
  else:
    for name, script in missing[:5]:
      res.add(f"Script ({name})", "FAIL", f"not found: {script}",
          "Run: bash fleet-update.sh ")
    for name, script, deployed_path in mismatched[:5]:
      res.add(f"Script content ({name})", "FAIL",
          f"{script} — deployed copy differs from repo source",
          f"REQUIRED: Run: fleet-update.sh to resync")


# ── Model default: a routing LABEL is not a model id ─────────────────────────
# `config/router-models.json` and ~/.hermes/jev/routing.json key their
# entries as `<label>:<provider>/<model>`, e.g.
# `openrouter:qwen/qwen3-coder-30b-a3b-instruct`. That label is Jev's routing
# currency, NOT a model id a provider accepts: sent verbatim it is answered
# `... is not a valid model ID` (HTTP 400, `not retryable` — observed live on
# this host 2026-11-16 in agent.log). Hermes does NOT fail loudly, because the
# request then falls through to `fallback_providers` — so every new session
# silently runs a DIFFERENT model than config.yaml asks for, and nothing
# reports it.
#
# The writer is the daily `orch-model-market-scan` cron: its STEP 1.2 re-points
# `config.yaml model.default` at "the new head", and every head in the Jev list
# is a label. Nothing consulted the shape of the value that reached config.yaml:
# `fleet_doctor.router_layer._current_model` merely TOLERATES a colon in `default` (it
# skips the provider prefixing and returns the value as-is), so the cost guard
# stayed green while the host was broken.
#
# A colon ALONE is not the tell — an Ollama tag (`qwen2.5:3b`) is a legitimate
# default (the ollama-setup skill sets exactly that), so firing on any colon
# would FAIL every local-model host forever. The two PROVABLE tells are:
#   (a) a colon followed by a provider-qualified `org/model` id, and
#   (b) a value carrying this host's OWN provider as a prefix.
def is_routing_label(value: str, provider: str = "") -> bool:
    """Is `value` a Jev routing label rather than a bare model id?"""
    if not value or ":" not in value:
        return False
    if provider and value.startswith(f"{provider}:"):
        return True
    _, _, rest = value.partition(":")
    return "/" in rest


def bare_model_id(value: str) -> str:
    """`openrouter:qwen/qwen3-coder-30b-a3b-instruct` -> `qwen/qwen3-coder-30b-a3b-instruct`."""
    _, _, rest = value.partition(":")
    return rest or value


def check_model_default(res) -> object:
    """Model default must be a BARE model id, never a Jev routing label.

    Silent when healthy (the healthy value needs no report) and silent when
    there is no Hermes config at all; FAIL when the label is found, because the
    cost is a silently mis-modeled host, not a crash.
    """
    exists, provider, default = config_model_state()
    if not exists:
        return res  # no config.yaml on this host — nothing to govern
    if not default:
        res.add("Model default", "WARN",
                "COULD NOT VERIFY — config.yaml exists but yields no model.default",
                "inspect the `model:` block (`hermes config get model.default`)")
        return res
    if is_routing_label(default, provider):
        res.add("Model default", "FAIL",
                f"model.default carries a Jev routing LABEL: {default} — the label is "
                f"routing currency, not a model id, so the provider answers 'is not a "
                f"valid model ID' (HTTP 400) and every new session silently runs a "
                f"fallback_providers model instead",
                f"hermes config set model.default {bare_model_id(default)}   "
                f"(strip the `label:` prefix; the provider belongs in model.provider)")
        return res
    return res


def classify_bridge_ownership(unit_names: set, owned_names: set,
                              declared: set, live: set,
                              platform_kind: str = "systemd") -> list:
    """The single-owner rule for the fleet cron bridge, in BOTH failure directions.

    A bridged job's owner is its systemd TIMER (Linux) or launchd plist
    (macOS, cycle 10482) and its Hermes row is removed deliberately on
    migration — so `owned + declared + not live` is the CORRECT migrated shape
    and must stay silent. The two failures are:

    * **ORPHAN TIMER** — a unit whose name is declared nowhere. The bridge
      generator only CREATES units (no prune step), so a retired job keeps
      firing from its timer and keeps delivering to the user with the cron gone
      from every listing. Real case (2026-10-02): a retired `orch-task-board-digest`
      kept delivering its daily digest. The manifest is what distinguishes this
      from the healthy migrated shape — a migrated job is still declared, a
      retired one had its manifest entry dropped.

    * **DOUBLE OWNERSHIP** — an OWNED unit whose name also has a Hermes
      `jobs.json` row. Two owners means the job runs twice, and the second run
      collides on shared state (`Errno 17`), which surfaces as a host health
      flap rather than an obvious double-fire. Verified live (2026-11-16):
      `agent-daily-bible-reading`'s bridge service started 01:00:08 and ran to
      01:01:25 while the Hermes row recorded `dispatched_at 01:00:55` — two
      independent dispatches, one minute.
      The DOUBLE condition tests `owned_names` (ENABLED units), NOT
      `unit_names` (any state): a job paused for a reason keeps a DISABLED
      unit/plist AND its Hermes row by design (the runbook's "leave those
      paused in Hermes") — that is the correct paused shape, not a second
      owner. Only an ENABLED unit beside a Hermes row is a real double fire
      (regression 2026-11-30: the launchd migration generated Disabled=true
      plists for paused jobs per the runbook, and the any-state set flagged
      them as DOUBLE OWNERSHIP).

    * **UNDECLARED TIMER** — a unit (any state) whose name is in neither the
      manifest nor `jobs.json`. This is NOT proof the job is retired: a wanted
      job can simply be missing from the manifest (a manifest gap). It is
      reported as needing a human decision, never asserted as a retirement.

    `platform_kind` selects the fix wording: "systemd" (Linux timers) or
    "launchd" (macOS plists). Returns `[{name, detail, fix}]`; an EMPTY list
    is the healthy world (every name has exactly one owner). Pure — the caller
    gathers the sets.
    """
    is_launchd = platform_kind == "launchd"
    owner_name = "launchd plist" if is_launchd else "systemd timer"
    out: list = []
    for name in sorted(set(unit_names)):
        if name not in declared:
            out.append({"name": name,
                        "detail": f"UNDECLARED {owner_name.upper()}: fleet-bridge unit for a name "
                                  "in neither cron-manifest.yaml nor jobs.json "
                                  "(stale timer OR a manifest gap — undetermined)",
                        "fix": (f"decide which: if the job is retired, "
                                f"launchctl bootout gui/$UID/com.fleet-bridge-{name} "
                                f"&& rm -f ~/Library/LaunchAgents/com.fleet-bridge-{name}.plist; "
                                f"if it is still wanted, add it to ops/install/cron-manifest.yaml")
                                if is_launchd else
                                (f"decide which: if the job is retired, "
                                f"systemctl --user disable --now fleet-bridge-{name}.timer "
                                f"&& rm -f ~/.config/systemd/user/fleet-bridge-{name}.*; "
                                f"if it is still wanted, add it to ops/install/cron-manifest.yaml")})
        elif name in owned_names and name in live:
            out.append({"name": name,
                        "detail": f"DOUBLE OWNERSHIP: {owner_name} AND a Hermes jobs.json row",
                        "fix": f"the {owner_name} owns it and its runner args are self-contained "
                               f"(--name/--script/--deliver inline) — drop the duplicate Hermes row "
                               f"(`hermes cron remove <id of {name}>`)"})
    return out


def check_cron_bridge_ownership(res) -> object:
    """3b. Every bridged name has exactly ONE owner.

    `check_cron_bridge_migration` covers the third direction (an eligible job
    with no unit). This covers the other two — see `classify_bridge_ownership`.
    """
    units = _bridge_unit_names()
    if not units:
        res.add("Cron bridge ownership", "INFO",
                "no fleet-bridge units installed — nothing to check")
        return res
    try:
        import yaml
        # Read the canonical manifest directly. `import cron_manifest` cannot
        # work here: that module lives in ops/scripts/manage/ and is NOT
        # deployed, so on a deployed host it raised ModuleNotFoundError and this
        # check could only ever say COULD NOT VERIFY (measured 2026-11-16).
        _manifest = FLEET_REPO / "ops" / "install" / "cron-manifest.yaml"
        if not _manifest.exists():
            raise FileNotFoundError(_manifest)
        declared = {str(r.get("name", "")) for r in (yaml.safe_load(_manifest.read_text()) or {}).get("crons", [])}
        declared.discard("")
    except Exception as exc:            # noqa: BLE001 — never swallow: say so
        # Fail closed on the CLAIM, not on the world: without the manifest we
        # cannot tell a migrated job from a retired one, so we report that we
        # could not verify rather than passing or guessing.
        res.add("Cron bridge ownership", "INFO",
                f"COULD NOT VERIFY bridge ownership — manifest unreadable: "
                f"{type(exc).__name__}: {exc}",
                fix="run under the fleet venv (PyYAML) and re-run the doctor")
        return res
    live = set()
    try:
        data = json.loads(JOBS_FILE.read_text()) if JOBS_FILE.exists() else {}
        rows = data.get("jobs", []) if isinstance(data, dict) else []
        live = {str(r.get("name", "")) for r in rows
                if isinstance(r, dict) and r.get("name")}
    except Exception as exc:            # noqa: BLE001 — never swallow: say so
        res.add("Cron bridge ownership", "INFO",
                f"COULD NOT VERIFY bridge ownership — jobs.json unreadable: "
                f"{type(exc).__name__}: {exc}",
                fix=f"read {JOBS_FILE} and re-run the doctor")
        return res
    platform_kind = "launchd" if platform.system() == "Darwin" else "systemd"
    owned = _bridge_owned_jobs()
    verdicts = classify_bridge_ownership(units, owned, declared, live, platform_kind)
    for v in verdicts:
        # Severity follows EVIDENCE, not suspicion. Double ownership is proven
        # harm (two dispatches observed), so it FAILs. An undeclared timer is
        # undetermined by construction — stale timer or manifest gap — so it is
        # INFO: it needs a human decision, but calling it a failure on every run
        # would be a permanent false alarm that trains people to ignore warnings.
        res.add("Cron bridge ownership", "FAIL" if "DOUBLE" in v["detail"] else "INFO",
                f"{v['name']}: {v['detail']}", fix=v["fix"])
    if not verdicts:
        res.add("Cron bridge ownership", "PASS",
                f"every one of {len(units)} bridged names has exactly one owner")
    return res


def check_cron_runtime_scripts(res):
  """Cron runtime path integrity: ~/.hermes/scripts must resolve to the SAME
  tree as ~/.steadfaste-fleet/scripts (fleet-update deploy target).

  The cron scheduler resolves every no_agent job's script against
  HERMES_HOME/scripts (cron/scheduler.py enforces containment there). If
  that path is a SEPARATE real directory instead of a symlink (or an
  equivalent resolution), the scheduler executes stale deployed files and
  `check_deploy_checksums` still reports PASS (it only checks
  ~/.steadfaste-fleet/scripts). Detected 2026-08-02: watchdog ran a frozen
  Jul-31 copy with legacy brain checks after the legacy → mycortex migration.

  Expected end state (fleet-update.sh): ~/.hermes/scripts is a symlink to
  ~/.steadfaste-fleet/scripts, OR both resolve to the same directory.
  """
  runtime = HERMES_HOME / "scripts"
  deploy = FLEET_DEPLOY_HOME / "scripts"

  try:
    runtime_resolved = runtime.resolve()
    deploy_resolved = deploy.resolve()
  except OSError:
    res.add("Cron runtime scripts", "FAIL", "cannot resolve script dirs",
        "Check permissions on ~/.hermes and ~/.steadfaste-fleet")
    return

  if not runtime.exists():
    res.add("Cron runtime scripts", "FAIL",
        f"{runtime} missing — scheduler will fail every no_agent cron",
        "Run: bash fleet-update.sh (it creates the symlink)")
    return
  if not deploy.exists():
    res.add("Cron runtime scripts", "WARN",
        f"{deploy} missing — deploy target absent",
        "Run: bash fleet-update.sh")
    return

  if runtime_resolved == deploy_resolved:
    if runtime.is_symlink():
      res.add("Cron runtime scripts", "PASS",
          f"{runtime.name} → {str(deploy_resolved).replace(str(HOME), '~')} (symlink)")
    else:
      res.add("Cron runtime scripts", "PASS",
          "resolves to the same directory as deploy target")
    return

  # Divergent real directory — the stale-cron-copy failure mode
  res.add("Cron runtime scripts", "FAIL",
      f"{runtime} is a separate directory from {deploy} — cron scripts run STALE copies",
      "Remove unique files from ~/.hermes/scripts (back them up first), then run: bash fleet-update.sh to symlink")

# The handler archives a message seconds after reading it; one whose handler crashed stays
# in 'processing' until its 120 s read timeout ends (agent-message-handler.py read_inbox).
STUCK_MSG_SETTLE_S = 20
STUCK_MSG_POLL_S = 2


def _bus_queue_info(queue, deadline):
  """The bus's own row for a queue: {name, depth, processing, dlq, parent, created}."""
  import base64
  import urllib.error
  import urllib.request
  from lib.fleet_bus import BUS_URL, FLEET_BUS_TOKEN, FLEET_BUS_AUTH
  # Try Bearer if token available, then fall back to Basic auth on 401/403.
  # The orchestrator bus accepts Basic (.env); a stale Bearer
  # token in .env must not mask the check as SKIP (2026-08-10).
  attempts = []
  if FLEET_BUS_TOKEN:
    attempts.append(("Bearer", FLEET_BUS_TOKEN))
  if FLEET_BUS_AUTH:
    attempts.append(("Basic", base64.b64encode(FLEET_BUS_AUTH.encode()).decode()))
  for scheme, creds in attempts:
    req = urllib.request.Request(f"{BUS_URL}/api/pgmq/queue/{queue}")
    if creds:
      req.add_header("Authorization", f"{scheme} {creds}")
    try:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise TimeoutError("Queue observation window expired")
      with urllib.request.urlopen(req, timeout=min(8, remaining)) as response:
        body = bytearray()
        while True:
          if time.monotonic() >= deadline:
            raise TimeoutError("Queue observation window expired")
          chunk = response.read1(8192)
          if not chunk:
            break
          body.extend(chunk)
        if time.monotonic() >= deadline:
          raise TimeoutError("Queue observation window expired")
        return json.loads(body)
    except urllib.error.HTTPError as e:
      if e.code not in (401, 403) or scheme == attempts[-1][0]:
        raise
  raise RuntimeError("no auth scheme accepted by bus")


def _settled_queue_counts(get_info):
  """Share one monotonic budget across all polls, sleeps and authentication attempts."""
  deadline = time.monotonic() + STUCK_MSG_SETTLE_S
  info = get_info(deadline)
  while info.get("processing", 0):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      break
    time.sleep(min(STUCK_MSG_POLL_S, remaining))
    if time.monotonic() >= deadline:
      break
    info = get_info(deadline)
  return info.get("depth", 0), info.get("processing", 0)


def _check_bus_e2e(res):
  """End-to-end bus test: config → health → self round-trip → stuck msgs → EXEC path."""
  try:
    from fleet_lib.paths import ensure_scripts_path
    ensure_scripts_path()
    from lib.fleet_bus import bus_send, bus_read, bus_archive, bus_archives, bus_health
  except (ImportError, RuntimeError) as _bus_import_err:
    res.add("Bus E2E test", "SKIP",
        f"fleet_bus.py not usable ({type(_bus_import_err).__name__}: {_bus_import_err}) — "
        "expected if bus config is absent on this agent")
    return

  agent = (os.environ.get("AGENT_NAME", "")
       or _read_config_from_bus_conf("AGENT_NAME")
       or os.environ.get("USER", "unknown"))
  queue = f"inbox_{agent}"

  # ── 1. Config check ──
  try:
    from lib.fleet_bus import BUS_URL, BUS_FALLBACK_URL
    bus_url = BUS_URL
    fallback_url = BUS_FALLBACK_URL
    if bus_url:
      res.add("Bus config (URL)", "PASS", f"BUS_URL set")
    else:
      res.add("Bus config (URL)", "FAIL", "BUS_URL not set", "Set FLEET_BUS_URL in .env")
    if fallback_url:
      res.add("Bus config (fallback)", "PASS", f"FALLBACK_URL set")
    else:
      res.add("Bus config (fallback)", "WARN", "No FALLBACK_URL configured",
          "Add FLEET_BUS_FALLBACK_URL in .env for resilience")
  except Exception:
    return # fleet_bus not importable — bus checks handled by earlier import guard

  # ── 2. Health check ──
  try:
    h = bus_health()
    status = h.get("status", "unknown")
    if status == "ok":
      res.add("Bus health", "PASS", f"Status: {status} — backend: {h.get('backend', '?')}")
    else:
      res.add("Bus health", "WARN", f"Status: {status}")
  except Exception as e:
    res.add("Bus health", "FAIL", str(e), "Check FLEET_BUS_URL in .env")
    return

  # ── 3. Self round-trip: send → read → archive ──
  test_cid = f"doctor-e2e-{os.urandom(4).hex()}"
  try:
    send_r = bus_send(queue, {
      "from": agent, "to": agent,
      "subject": "DOCTOR_TEST", "correlation_id": test_cid,
      "body": json.dumps({"test": True}),
    })
    if not send_r or not send_r.get("msg_id"):
      res.add("Bus self (send)", "FAIL", f"No msg_id returned: {send_r}",
          "Check auth credentials in .env")
      return
  except Exception as e:
    res.add("Bus self (send)", "FAIL", str(e),
        "Check: curl -u user:pass FLEET_BUS_URL/api/pgmq/send")
    return

  # Read back OUR probe. A concurrent real message (peer EXEC_RESULT etc.)
  # may be read first — archive it (the handler would archive it on its
  # next poll anyway; leaving it unarchived would falsely trip the
  # stuck-msgs check below) and KEEP reading until the message with
  # test_cid is found. Previously the first read was accepted
  # unconditionally: a foreign message got archived, OUR probe stayed
  # pending, and the stuck-msgs check false-alarmed with health
  # ISSUES_DETECTED (observed 2026-08-13: doctor consumed kustos/joseph
  # EXEC_RESULTs and left doctor-e2e probes in inbox_moses).
  read_r = None
  for attempt in range(5):
    cand = bus_read(queue, vt=30)
    if not cand or not cand.get("msg_id"):
      time.sleep(0.5)
      continue
    c_body = cand.get("body", {})
    if not isinstance(c_body, dict):
      c_body = {}
    if c_body.get("correlation_id") == test_cid:
      read_r = cand
      break
    # Foreign message consumed by this read — archive it and keep looking.
    try:
      bus_archive(queue, cand["msg_id"])
    except Exception:
      pass
    time.sleep(0.5)

  if not read_r or not read_r.get("msg_id"):
    # Probe not read back — the message-handler may have silently archived
    # it (DOCTOR_TEST is on its silent-archive list). Verify via the
    # archive log before declaring failure.
    # Scan WIDE (2026-09-23): a 10-message / 2-minute window false-FAILed on a
    # busy bus — the probe had been consumed and archived, just beyond the
    # window. A ❌ on this governance-critical check is what makes agents loop,
    # so err on the side of finding it.
    consumed = False
    try:
      recent = bus_archives(queue, limit=50, since_minutes=5)
      consumed = any(
        (m.get("body") or {}).get("correlation_id") == test_cid
        or m.get("correlation_id") == test_cid
        for m in recent
      )
    except Exception:
      pass
    if consumed:
      res.add("Bus self (send→read→archive)", "PASS",
          "probe consumed by message-handler — bus path OK")
      return
    res.add("Bus self (read)", "FAIL", "No message read back after send",
        "Message may have been consumed by another process or VT expired")
    return

  body = read_r.get("body", {})
  if not isinstance(body, dict):
    body = {}

  cid = body.get("correlation_id", "")
  cid_ok = cid == test_cid
  arch_ok = bus_archive(queue, read_r["msg_id"])

  if cid_ok and arch_ok:
    res.add("Bus self (send→read→archive)", "PASS",
        f"correlation_id match — full cycle OK")
  else:
    res.add("Bus self (send→read→archive)", "WARN",
        f"Probe read but archive/cid check failed (cid={cid[:12] or '?'})",
        "Check PGMQ archive endpoint")
    return

  # ── 4. Stuck processing messages ──
  # Catches the exact symptom on Esther: handler reads but crashes before archive,
  # leaving messages stuck in 'processing' state that loop forever on VT expiry.
  # Query PGMQ API directly since health endpoint returns queue count, not per-queue details.
  # One look is not enough: a healthy message is in 'processing' too, between the
  # handler's read and its archive (it blocked a push that way, 2026-12-31).
  try:
    pending_count, processing_count = _settled_queue_counts(lambda deadline: _bus_queue_info(queue, deadline))
    if processing_count > 0:
      # Counts alone cannot distinguish a stuck message from healthy turnover.
      res.add("Bus stuck msgs", "WARN",
          f"{queue} stayed busy during the {STUCK_MSG_SETTLE_S}s check. "
          f"{processing_count} message(s) processing at the last check.",
          "Check individual message ages and handler logs for stalled delivery")
    elif pending_count > 0:
      res.add("Bus stuck msgs", "WARN",
          f"{pending_count} pending message(s) in {queue} — may be normal",
          "Check if another agent is sending to your inbox")
    else:
      res.add("Bus stuck msgs", "PASS",
          "No stuck messages — queue empty and healthy")
  except Exception as e:
    res.add("Bus stuck msgs", "SKIP",
        f"Cannot query queue stats: {e}")

  # ── 4b. Delivery age — messages that arrived but sit unread ──
  # Delivered ≠ usable (2026-09-23): an inbox-only agent can be healthy,
  # reachable and busy elsewhere while nobody consumes its queue — five
  # messages sat unread for over an hour and the sender had no way to see it.
  # Peek is non-destructive, so the receiving agent is not disturbed.
  try:
    import base64
    import urllib.error
    import urllib.request
    from datetime import datetime, timezone
    from lib.fleet_bus import BUS_URL, FLEET_BUS_TOKEN, FLEET_BUS_AUTH

    agents = _known_agent_names()

    attempts = []
    if FLEET_BUS_TOKEN:
      attempts.append(("Bearer", FLEET_BUS_TOKEN))
    if FLEET_BUS_AUTH:
      attempts.append(("Basic", base64.b64encode(FLEET_BUS_AUTH.encode()).decode()))

    if not agents or not attempts:
      res.add("Bus delivery age", "SKIP",
          f"nothing to scan (agents={len(agents)}, auth_schemes={len(attempts)})")
    else:
      STALE_MIN = 60
      stale = []
      unparsable = 0
      for agent in agents:
        # Queue names are lowercase (inbox_titus) while the registry keys are
        # display-cased (Titus) — a case mismatch silently scanned nothing.
        qname = f"inbox_{str(agent).lower()}"
        msgs = []
        for scheme, creds in attempts:
          req = urllib.request.Request(
              f"{BUS_URL}/api/pgmq/peek/{qname}?limit=50")
          if creds:
            req.add_header("Authorization", f"{scheme} {creds}")
          try:
            msgs = json.loads(
                urllib.request.urlopen(req, timeout=8).read().decode()).get("messages", [])
            break
          except urllib.error.HTTPError as e:
            if e.code not in (401, 403) or scheme == attempts[-1][0]:
              raise
        if not msgs:
          continue
        oldest = None
        for m in msgs:
          body = m.get("body")
          if isinstance(body, str):
            try:
              body = json.loads(body)
            except (json.JSONDecodeError, TypeError):
              body = {}
          # Prefer the SERVER's enqueued_at (tz-aware, +00) — a body
          # timestamp is written by the sender in host-local time with no
          # offset, so reading it as UTC puts a KST message hours in the
          # FUTURE and hides real backlog (2026-09-23).
          raw = m.get("enqueued_at") or m.get("created_at") or m.get("inserted_at")
          naive_is_local = False
          if not raw and isinstance(body, dict):
            raw = body.get("timestamp") or body.get("sent_at")
            naive_is_local = bool(raw)
          if not raw:
            continue
          try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
          except ValueError:
            continue
          if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.now().astimezone().tzinfo if naive_is_local else timezone.utc)
          if oldest is None or ts < oldest:
            oldest = ts
        if oldest is None:
          unparsable += 1
          continue
        age_min = int((datetime.now(timezone.utc) - oldest).total_seconds() / 60)
        if age_min >= STALE_MIN:
          stale.append(f"{qname}: {len(msgs)} pending, oldest {age_min}m")
      if stale:
        res.add("Bus delivery age", "WARN", "; ".join(stale),
            "Delivered but unread — the receiving agent is not consuming its queue "
            "(check its inbox cron/poller); a handoff here is NOT usable yet")
      else:
        res.add("Bus delivery age", "PASS",
            f"no inbox holds a message older than {STALE_MIN}m"
            + (f" ({unparsable} queue(s) had no parsable timestamp)" if unparsable else ""))
  except Exception as e:
    res.add("Bus delivery age", "SKIP", f"cannot scan delivery age: {e}")

  # ── 5. Handler script check ──
  # Verify the handler script exists at the expected path (will be what processes EXEC)
  handler_path = FLEET_DEPLOY_HOME / "scripts" / "agent-message-handler.py"
  if handler_path.is_file():
    handler_size = os.path.getsize(handler_path)
    res.add("Bus handler", "PASS",
        f"agent-message-handler.py exists ({handler_size} bytes)")
  else:
    res.add("Bus handler", "FAIL",
        "agent-message-handler.py not found at expected path",
        f"Run: fleet-update.sh (expected at {handler_path})")


def _known_agent_names() -> list:
  """Agent names from the local registry (display-cased keys included).

  One reader for both the bus delivery-age check and the metrics arrival check —
  two copies of this parsing would drift. Missing/unreadable registry → [].
  """
  names = []
  try:
    registry_path = FLEET_DEPLOY_HOME / "state" / "agent-registry.json"
    if registry_path.is_file():
      reg = json.loads(registry_path.read_text())
      # Shape: {"version":…, "agents": {name: {name, role, host, …}}}
      entries = reg.get("agents", reg) if isinstance(reg, dict) else reg
      if isinstance(entries, dict):
        for key, val in entries.items():
          name = val.get("name") if isinstance(val, dict) else None
          name = name or key
          if isinstance(name, str) and name and not name.startswith("_"):
            names.append(name)
      elif isinstance(entries, list):
        names = [a.get("name") for a in entries if isinstance(a, dict) and a.get("name")]
  except Exception:
    return []
  return sorted({n for n in names if isinstance(n, str) and n})


VM_QUERY_DEFAULT = "http://127.0.0.1:8428"


def _env_file_value(key: str) -> str:
  """Read one KEY=value from the agent env file (no sourcing, no code execution).

  Precedence matches agent-push-metrics.sh: the ONE canonical fleet env
  (~/steadfaste-fleet/.env), then the legacy ~/.steadfaste-fleet/steadfaste-fleet.env.
  The deploy dir (~/.steadfaste-fleet) holds no .env — it is a deployed path.
  """
  for path in (FLEET_ENV_FILE,
               FLEET_DEPLOY_HOME / "steadfaste-fleet.env"):
    try:
      if not path.is_file():
        continue
      for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if line.startswith(f"{key}="):
          return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
      continue
  return ""


def _split_sink_url(url: str):
  """(base without userinfo, basic-auth header value) from a push URL."""
  import base64
  import re as _re
  m = _re.match(r"^(https?://)(?:([^@/]*)@)?([^/]+)", url or "")
  if not m:
    return (url or "").rstrip("/"), ""
  scheme, userinfo, host = m.group(1), m.group(2) or "", m.group(3)
  return f"{scheme}{host}", (base64.b64encode(userinfo.encode()).decode() if userinfo else "")


def _push_sink_candidates() -> list:
  """(base, auth) for the sinks THIS host pushes to, in push order, then local.

  Why derive instead of hardcoding: the check must ask the sink that actually
  receives. On a host whose fleet sink is a peer (primary refused, fallback
  serving), a hardcoded local query would report an empty sink while the data
  was arriving elsewhere — the check would be blind in exactly the situation it
  exists for.

  The base NEVER carries userinfo (so no message can leak it); the credential
  travels separately as a ready Basic-auth header, because the sink's nginx
  blocks are behind htpasswd and an unauthenticated query just 401s.
  """
  cands = []
  for key in ("VICTORIA_METRICS_URL", "VICTORIA_METRICS_FALLBACK_URL"):
    val = _env_file_value(key)
    if val:
      cands.append(_split_sink_url(val))
  cands.append((VM_QUERY_DEFAULT, ""))

  seen, out = set(), []
  for base, auth in cands:
    if base not in seen:
      seen.add(base)
      out.append((base, auth))
  return out


def _vm_json(url: str, timeout: int = 8, auth: str = ""):
  import urllib.request
  req = urllib.request.Request(url)
  if auth:
    req.add_header("Authorization", f"Basic {auth}")
  with urllib.request.urlopen(req, timeout=timeout) as resp:
    return json.loads(resp.read().decode())


def evaluate_metrics_arrival(vm_base: str, *, metric: str = "node_uptime_seconds",
                             stale_min: int = 30, roster=(), timeout: int = 8,
                             auth: str = ""):
  """Sink-side view: which agents have PUSHED, and how long ago.

  Push transports data but cannot report its own absence. A host whose push cron
  is paused, whose env lost VICTORIA_METRICS_URL, or whose sink port was never
  deployed sends nothing — and silence looks exactly like health. That is how one
  missing nginx block caused 1053 consecutive client-side failures while the sink
  never noticed that nobody had arrived (2026-09-24). This asks VictoriaMetrics
  directly; it reads the query API and writes nothing.

  Returns (level, detail, suggestion).
  """
  import urllib.parse  # noqa: F401  (kept local: checks.py imports lazily)
  base = (vm_base or VM_QUERY_DEFAULT).rstrip("/")

  # 1. Which agents exist in the pushed series at all?
  try:
    labels = _vm_json(f"{base}/api/v1/label/agent/values", timeout, auth).get("data", [])
  except Exception as e:
    return ("INFO",
            f"no metrics sink reachable at {base} ({type(e).__name__}) — arrival not verifiable",
            "A host without VictoriaMetrics is legitimate (the push is optional). "
            "If this host IS the sink, check the service and the xx005 block.")
  labels = sorted({str(a) for a in labels if str(a).strip()})
  if not labels:
    return ("INFO",
            f"sink {base} reachable but holds NO agent series — nothing has ever "
            "arrived here",
            "If agents are supposed to push to this sink, the path into it is "
            "broken: check the sink block (metrics-sink.conf / port xx005) and "
            "each agent's VICTORIA_METRICS_URL. "
            "docs/runbooks/push-metrics-nginx-deploy.md")

  # 2. Freshness per agent — seconds since the newest sample of `metric`.
  stale, no_sample = [], []
  for agent in labels:
    query = f'time() - timestamp({metric}{{agent="{agent}"}})'
    try:
      result = _vm_json(
          f"{base}/api/v1/query?query=" + urllib.parse.quote(query), timeout, auth
      ).get("data", {}).get("result", [])
    except Exception:
      no_sample.append(agent)
      continue
    if not result:
      no_sample.append(agent)
      continue
    try:
      age_s = float(result[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
      no_sample.append(agent)
      continue
    if age_s >= stale_min * 60:
      stale.append(f"{agent}: last push {int(age_s // 60)}m ago")

  # Case matters: registry keys are display-cased (Moses) while the pushed label
  # is whatever AGENT_NAME held (moses) — comparing raw strings labelled every
  # agent "never pushed", including the host doing the checking.
  roster_by_lower = {str(n).lower(): str(n) for n in roster}
  label_lowers = {l.lower() for l in labels}
  never = sorted(roster_by_lower[n] for n in roster_by_lower if n not in label_lowers)
  arrived = [roster_by_lower.get(l.lower(), l) for l in labels]

  suffix = f"; arrived: {', '.join(arrived[:8])}{'…' if len(arrived) > 8 else ''}"
  if no_sample:
    suffix += f"; no {metric} sample for: {', '.join(no_sample)}"
  if never:
    suffix += (f"; {len(never)} known agent(s) not seen at this sink "
               f"({', '.join(never[:5])}{'…' if len(never) > 5 else ''}) — "
               "expected if they push elsewhere or have no VICTORIA_METRICS_URL")

  if stale:
    return ("WARN",
            "; ".join(stale) + suffix,
            "Push works but lately nobody arrived from these agents — check the "
            "agent's push cron and its sink URL (000 = no listener, 401 = auth). "
            "See docs/runbooks/push-metrics-nginx-deploy.md.")
  return ("PASS",
          f"{len(labels)} agent(s) pushed within {stale_min}m" + suffix,
          "")


def check_metrics_arrival(res):
  """4d. Sink-side arrival: did every pushing agent actually arrive lately?"""
  try:
    metric = fleet_env_get("VM_FRESHNESS_METRIC", "node_uptime_seconds")
    stale_min = int(fleet_env_get("METRICS_STALE_MINUTES", "30"))
    roster = _known_agent_names()

    explicit = fleet_env_get("VM_QUERY_URL", "").strip()
    bases = [_split_sink_url(explicit)] if explicit else _push_sink_candidates()

    tried = []
    for base, auth in bases:
      try:
        _vm_json(f"{base}/api/v1/label/agent/values", 8, auth)
      except Exception as e:
        tried.append(f"{base} ({type(e).__name__})")
        continue
      level, detail, suggestion = evaluate_metrics_arrival(
          base, metric=metric, stale_min=stale_min, roster=roster, auth=auth)
      res.add("Metrics arrival age", level, detail, suggestion)
      return

    res.add("Metrics arrival age", "INFO",
        "no push sink reachable — arrival not verifiable (tried: "
        + ("; ".join(tried) or "none configured") + ")",
        "Expected on a host that neither pushes nor hosts a sink. Otherwise check "
        "the sink service and this agent's VICTORIA_METRICS_URL.")
  except Exception as e:
    res.add("Metrics arrival age", "SKIP", f"cannot evaluate arrival: {e}")


def _check_self_stale(res):
  """Check if the running doctor is stale vs the repo source."""
  try:
    # This script's deployed path vs repo source path
    deployed = Path(__file__).resolve()
    repo_source = FLEET_REPO / "ops" / "scripts" / "manage" / "fleet_doctor" / "checks.py"

    if not repo_source.is_file():
      res.add("Doctor self", "SKIP", "Cannot find repo source to compare versions")
      return

    # Compare content hash — tolerate small mtime drift from deploy/copy latency
    import hashlib as _hl
    # Strip SOURCE header from deployed copy before hashing (fleet-update.sh
    # adds it; since 2026-08-02 the header sits BELOW the shebang)
    _raw = deployed.read_bytes()
    _text = _raw.decode("utf-8", errors="surrogateescape")
    _lines = _text.splitlines(keepends=True)
    # New layout: shebang line 0, header lines 1-3 → keep shebang, drop header
    if len(_lines) >= 4 and _lines[0].startswith("#!") and _lines[1].startswith("# SOURCE:") and "Do NOT edit" in _lines[2]:
      _content = "".join([_lines[0]] + _lines[4:])
    # Legacy layout: header lines 0-2, content (incl. shebang) from line 3
    elif len(_lines) >= 3 and _lines[0].startswith("# SOURCE:") and "Do NOT edit" in _lines[1]:
      _content = "".join(_lines[3:])
    else:
      _content = _text
    deployed_hash = _hl.md5(_content.encode("utf-8", errors="surrogateescape")).hexdigest()
    repo_hash = _hl.md5(repo_source.read_bytes()).hexdigest()

    if deployed_hash != repo_hash:
      res.add("Doctor version", "WARN",
          "Running older version — repo source differs",
          "Run: fleet-update.sh ")
    else:
      res.add("Doctor version", "PASS", "Deployed version matches repo")
  except Exception as e:
    res.add("Doctor self", "SKIP", f"Version check error: {e}")


def _check_required_tools(res):
  """Verify runtime tools exist on PATH. Prevents silent 'command not found'
  failures (the jq incident: contact-orchestrator.sh depended on jq, which was in no
  prereq list — hosts without it broke at runtime)."""
  import shutil
  tools = {
    "python3": "runtime scripts (contact-orchestrator.sh, handler, doctor)",
    "git": "repo pull/push, hooks",
    "curl": "bus HTTP client, doctor HTTP checks, health pings",
  }
  # jq is intentionally NOT required — scripts must use python3 for JSON.
  # bash >= 4 is checked by fleet-update.sh itself.
  for tool, used_by in tools.items():
    if shutil.which(tool):
      res.add(f"Tool ({tool})", "PASS", f"found — {used_by}")
    else:
      res.add(f"Tool ({tool})", "FAIL",
          f"missing — required for {used_by}",
          f"Install: {tool} via your package manager (see docs/setup-reference.md)")


def check_services(res):
  """4. Service health: external endpoints, Ollama, mycortex, bus, and self-version."""
  _check_self_stale(res)
  _check_required_tools(res)
  # External services are orchestrator-only (Dashboard, Langfuse, Agent Bus)
  if AGENT_ROLE == "orchestrator":
    for name, url, expected in EXTERNAL_SERVICES:
      try:
        code = http_get(url, timeout=8)
      except Exception as e:
        res.add(f"Service ({name})", "FAIL", f"Connection error: {e}", "Check nginx")
        continue
      if code == expected or code in ("200", "301", "302", "401"):
        res.add(f"Service ({name})", "PASS", f"HTTP {code}")
      elif code == "000":
        res.add(f"Service ({name})", "FAIL", "Connection refused", "Check nginx")
      else:
        res.add(f"Service ({name})", "WARN", f"HTTP {code} (unexpected)")

  # Agent Bus direct health
  if bus_server_running():
    bus_url = run_bg([CURL, "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "http://127.0.0.1:8903/health", "--max-time", "5"])
    if bus_url == "200":
      res.add("Agent Bus (direct)", "PASS",
          "HTTP 200 — bus service healthy via localhost:8903")
    elif bus_url == "000":
      res.add("Agent Bus (direct)", "FAIL",
          "fleet-bus process running but port 8903 unreachable",
          "Check: systemctl status fleet-bus (system) or systemctl --user status fleet-bus")
    else:
      res.add("Agent Bus (direct)", "FAIL",
          f"HTTP {bus_url} — unexpected response",
          "Check: systemctl status fleet_bus (system) or systemctl --user status fleet_bus")
  else:
    def _get_conf(key):
      val = os.environ.get(key, "")
      if val:
        return val
      conf = Path.home() / "steadfaste-fleet" / ".env"
      if conf.exists():
        for line in conf.read_text().splitlines():
          if line.startswith(f"{key}="):
            v = line.split("=", 1)[1].strip().strip("\"'")
            if v and "127.0.0.1" not in v:
              return v
      return ""
    bus_url = _get_conf("FLEET_BUS_URL")
    bus_fallback = _get_conf("FLEET_BUS_FALLBACK_URL")
    if bus_url or bus_fallback:
      parts = []
      if bus_url:
        parts.append("BUS_URL set")
      if bus_fallback:
        parts.append("FALLBACK_URL set")
      res.add("Agent Bus (direct)", "PASS",
          "Bus configured: " + " & ".join(parts))
    else:
      res.add("Agent Bus (direct)", "FAIL",
          "No bus URLs configured",
          "Set FLEET_BUS_URL (and FLEET_BUS_FALLBACK_URL) in .env")

  _check_bus_e2e(res)

  # Non-orch guard: detect orchestrator-only services running on non-orch agents
  if AGENT_ROLE != "orchestrator":
    if bus_server_running():
      res.add("Bus (non-orch guard)", "WARN",
          "fleet_bus process running on non-orch agent — should only run on orchestrator hosts",
          "Stop: systemctl stop fleet-bus (system) or systemctl --user stop fleet-bus; then disable")

  # Ollama
  out = run_bg([CURL, "-s", "http://localhost:11434/api/tags", "--max-time", "5"])
  if out:
    try:
      models = json.loads(out).get("models", [])
      if models:
        res.add("Ollama", "PASS", f"{len(models)} model(s) loaded")
      else:
        res.add("Ollama", "WARN", "Running but no models", "Run: ollama pull <model>")
    except json.JSONDecodeError:
      res.add("Ollama", "WARN", "Responding but not returning model list")
  else:
    res.add("Ollama", "FAIL", "Not reachable on localhost:11434",
        "Run: systemctl --user start ollama || ollama serve")

  # Worker service conflict check
  if IS_LINUX:
    worker = "fleet-agent-worker"
    worker_active = run_bg(["systemctl", "--user", "is-active", worker], timeout=5).strip()
    if worker_active != "active":
      old = run_bg(["systemctl", "--user", "is-active", "hermes-agent-worker"], timeout=5).strip()  # old name
      if old == "active":
        worker, worker_active = "hermes-agent-worker", old  # old name
    if worker_active == "active":
      handler_cron_active = run_bg(["crontab", "-l"], timeout=5)
      has_handler = "agent-message-handler" in handler_cron_active
      if has_handler:
        res.add("worker-service", "WARN",
            f"{worker} active + agent-message-handler cron — "
            "worker consumes inbox messages with vt=120 and skips non-workflow types, "
            "preventing the handler from seeing them",
            f"Stop/disable: systemctl --user stop {worker} && "
            f"systemctl --user disable {worker} && "
            f"rm ~/.config/systemd/user/{worker}.service && "
            "systemctl --user daemon-reload")
      else:
        res.add("worker-service", "PASS",
            f"{worker} active (no handler cron — no conflict)")
    elif worker_active == "inactive" or "inactive" in worker_active:
      res.add("worker-service", "PASS", f"{worker} not active")
    elif worker_active:
      res.add("worker-service", "WARN",
          f"{worker} state: {worker_active}",
          f"systemctl --user status {worker}")


# Canonical user-unit table per agent role (units/1 evidence 2026-12-03:
# docs/evidence/units1-canonical-names-2026-12-03.md — four-host survey, corr
# units1-{selftest,joseph,kustos,mosesc}-20261203, all exit 0). The stale-units
# check exempts these from the "stale leftover" FAIL: a canonical unit in
# failed state is a real service issue handled by the service checks, not a
# duplicate file. `steadfaste-fleet-langfuse.service` was REMOVED — absent on
# all four hosts (langfuse = docker compose), so it exempted nothing real.
CANONICAL_USER_UNITS = {
  "orchestrator": {
    "fleet-bus.service",              # esther, moses
    "fleet-dashboard.service",        # esther, moses
    "fleet-gateway.service",          # old name, until fleet-update renames it
    "fleet-gateway-hermes.service",   # a Hermes-backed gateway, renamed
    "fleet-gateway-claude.service",   # moses — claude bot (per-agent, 2026-12-04)
    "fleet-gateway-pi.service",       # moses — pi bot (per-agent, 2026-12-07)
    "hermes-gateway.service",         # all surveyed hosts
    "health-vector.service",          # all surveyed hosts
    "ollama.service",                 # esther, joseph, kustos
    "moses-restic-backup.service",    # moses
  },
  "server": {
    "hermes-gateway.service",         # all surveyed hosts
    "health-vector.service",          # all surveyed hosts
    "ollama.service",                 # joseph, kustos
    "com.ollama.serve.service",       # kustos
    "fleet-agent-worker.service",     # joseph
    "hermes-agent-worker.service",    # old name, until moved
    "fleet-update.timer",             # daily update
    "cortex-dashboard.service",       # joseph
    "homebrew.postgresql@14.service", # joseph
    "com.hermes.cortex-update.timer", # joseph
    # Pre-mycortex units are NOT exempt: the brain was renamed to mycortex
    # (2026-08-21 sweep; the autopilot is superseded by the
    # agent-mycortex-sync cron — see docs/cron-schedules.md). Any legacy-named
    # unit still present is a stale leftover and must be flagged, not exempted.
  },
}


def check_system(res):
  """5. System resources: disk, memory, systemd service scope."""
  if IS_LINUX:
    # Systemd scope is DESIGN-AWARE (2026-09-08). fleet-update.sh is
    # explicitly scope-aware: on migrated hosts Hermes services (gateway,
    # fleet-bus, dashboard, health-vector) run as SYSTEM units
    # (multi-user.target) by design. A flat WARN whenever any hermes-*.service
    # exists in /etc/systemd/system/ was a false positive on those hosts, and
    # its suggested remediation (rm /etc/systemd/system/hermes-*.service)
    # would break the running gateway.
    # Rule: PASS when the system Hermes units are present AND active (valid
    # migrated-host system scope). WARN only when a system unit file exists
    # but its service is NOT active — a stale/misconfigured unit that may
    # indicate a real scope problem.
    out = run_bg(["sh", "-c", "ls /etc/systemd/system/hermes-*.service 2>/dev/null"], timeout=5)
    units = [u.strip() for u in out.strip().splitlines() if u.strip()] if out.strip() else []
    if units:
      inactive = []
      for u in units:
        name = Path(u).name
        st = run_bg(["systemctl", "is-active", name], timeout=5).strip()
        # 'masked' / 'inactive' units are deliberately disabled (e.g. the
        # hermes-user-boot.service mask symlink → /dev/null from the 09-01
        # user-scope decision). A disabled system unit is NOT a scope problem.
        if st in ("inactive", "masked", "disabled", "not-found"):
          continue
        if st != "active":
          inactive.append(f"{name} ({st})")
      if inactive:
        res.add("Systemd scope", "WARN",
            f"{len(units)} Hermes service(s) in /etc/systemd/system/, {len(inactive)} not active: "
            + ", ".join(inactive),
            "Check why the system unit is inactive: systemctl status <unit>. If user-scope is "
            "intended, remove the system unit and install under ~/.config/systemd/user/.")
      else:
        res.add("Systemd scope", "PASS",
            f"{len(units)} Hermes service(s) in /etc/systemd/system/ all active "
            "(migrated-host system scope is a valid design)")
    else:
      res.add("Systemd scope", "PASS", "no system-level Hermes services (all user-level)")

  out = run_bg(["df", "-h", "/"], timeout=5)
  if out:
    lines = out.strip().split("\n")
    if len(lines) >= 2:
      parts = lines[-1].split()
      if len(parts) >= 5:
        used = parts[2]
        avail = parts[3]
        pct = parts[4].rstrip("%")
        try:
          pct_int = int(pct)
          if pct_int < 80:
            status = "PASS"
            fix = ""
          elif pct_int < 90:
            status = "WARN"
            fix = "Free space: sudo journalctl --vacuum-size=500M; sudo apt autoremove"
          else:
            status = "FAIL"
            fix = "Free space: sudo journalctl --vacuum-size=500M; sudo apt autoremove"
          res.add("Disk usage", status, f"{used} used / {avail} free ({pct}%)", fix)
        except ValueError:
          print("expected — silently handled", file=sys.stderr)

  if IS_MAC:
    total_mem = run_bg(["sysctl", "-n", "hw.memsize"], timeout=5)
    if total_mem.isdigit():
      total_gb = int(total_mem) / 1073741824
      vm_out = run_bg(["vm_stat"], timeout=5)
      pages_free = pages_spec = pages_purge = 0
      for line in vm_out.split("\n"):
        m = re.search(r"Pages free:\s+(\d+)", line)
        if m:
          pages_free = int(m.group(1))
        m = re.search(r"Pages speculative:\s+(\d+)", line)
        if m:
          pages_spec = int(m.group(1))
        m = re.search(r"Pages purgable:\s+(\d+)", line)
        if m:
          pages_purge = int(m.group(1))
      total_pages = int(total_mem) / 16384
      used_pages = total_pages - pages_free - pages_spec - pages_purge
      used_gb = used_pages * 16384 / 1073741824
      res.add("Memory", "PASS", f"{used_gb:.1f}G used / {total_gb:.0f}G total")
  else:
    out = run_bg(["free", "-h"])
    if out:
      for line in out.split("\n"):
        if line.startswith("Mem:"):
          parts = line.split()
          if len(parts) >= 3:
            res.add("Memory", "PASS", f"{parts[2]} used / {parts[1]} total")
          break

  if IS_LINUX:
    ss_out = run_bg(["ss", "-tlnp"], timeout=5)
    if ss_out:
      exposed = []
      for line in ss_out.splitlines():
        if "0.0.0.0:11434" in line and "ollama" in line.lower():
          exposed.append("Ollama on 0.0.0.0:11434")
        elif "0.0.0.0:8903" in line:
          exposed.append("Agent Bus on 0.0.0.0:8903")
        elif "0.0.0.0:4000" in line and "langfuse" in line.lower():
          exposed.append("Langfuse on 0.0.0.0:4000")
      if exposed:
        for e in exposed:
          res.add("Network safety", "WARN",
              f"{e} — exposed to all network interfaces",
              "Configure nginx to proxy and bind service to 127.0.0.1 only")
      else:
        res.add("Network safety", "PASS", "no services exposed on 0.0.0.0")

  if IS_LINUX:
    linger_out = run_bg(["loginctl", "show-user", os.environ.get("USER", "moses")], timeout=5)
    if "Linger=yes" in linger_out or "Linger=on" in linger_out:
      res.add("Systemd linger", "PASS", "enabled — user services survive reboot")
    else:
      res.add("Systemd linger", "WARN",
          "NOT enabled — user services die on logout/reboot",
          "Run: sudo loginctl enable-linger $(whoami)")

  # ── Stale systemd units check ──
  # Catches duplicate/stale .service files still enabled and hitting restart limits.
  # The expected set is the canonical user-unit table per role (CANONICAL_USER_UNITS
  # above, driven from units/1 evidence 2026-12-03). A canonical unit in failed
  # state is a real service issue handled by the service checks — NOT a stale
  # leftover, so it must not be reported here. Host-specific orchestrator gateway
  # (fleet-gateway-<host>0001.service) is added at runtime.
  # Units that are DISABLED (intentionally stopped — e.g. decommissioned
  # legacy brain autopilot/sync) are skipped: a disabled unit in failed
  # state is the intended post-decommission state, not an operational issue.
  expected_user_units = set(CANONICAL_USER_UNITS.get(AGENT_ROLE, ()))
  if IS_LINUX:
    if AGENT_ROLE == "orchestrator":
      host = (run_bg(["hostname", "-s"], timeout=5) or "").strip()
      if host:
        expected_user_units.add(f"fleet-gateway-{host}0001.service")
    failed = run_bg(["systemctl", "--user", "list-units", "--state=failed",
             "--no-legend", "--no-pager"], timeout=5)
    stale = []
    if failed and failed.strip():
      for line in failed.strip().split("\n"):
        parts = line.split()
        if len(parts) < 3:
          continue
        # Format: [bullet] UNIT LOAD ACTIVE SUB DESCRIPTION
        # bullet column only present for failed/masked units
        offset = 1 if parts[0] == "●" else 0
        unit = parts[offset]
        load_state = parts[offset + 1] if len(parts) > offset + 1 else ""
        # Skip masked units (system portal services on headless servers)
        if load_state == "masked":
          continue
        if unit not in expected_user_units:
          # Skip DISABLED units — intentionally stopped (decommissioned)
          en = run_bg(["systemctl", "--user", "is-enabled", unit], timeout=5)
          if en.strip() == "disabled":
            continue
          stale.append(unit)
    if stale:
      names = ", ".join(stale)
      res.add("Systemd stale units", "FAIL",
          f"{len(stale)} stale/failed unit(s): {names}",
          "systemctl --user disable --now <unit> && "
          "rm ~/.config/systemd/user/<unit> && "
          "systemctl --user daemon-reload")
    else:
      res.add("Systemd stale units", "PASS", "no unexpected failed units")

  # ── Crash-loop detection ──
  # Units stuck in `activating (auto-restart)` never transition to `failed`,
  # so the stale-units check above misses them entirely. A duplicate unit
  # fighting for the same port (e.g. com.hermes.health-server.service vs
  # hermes-health-server.service, both running health-vector.py --serve 8905)
  # fails on bind and restarts forever — NRestarts climbs into the hundreds
  # while the doctor stays silent because the unit is "activating", not failed.
  # Signal: substate `auto-restart` = systemd between restart attempts.
  if IS_LINUX:
    activating = run_bg(["systemctl", "--user", "list-units", "--state=activating",
             "--no-legend", "--no-pager"], timeout=5)
    crash = []
    if activating and activating.strip():
      for line in activating.strip().split("\n"):
        if "auto-restart" not in line:
          continue
        parts = line.split()
        offset = 1 if parts and parts[0] == "\u25cf" else 0
        if len(parts) <= offset:
          continue
        unit = parts[offset]
        nrestarts = run_bg(["systemctl", "--user", "show", unit,
                 "-p", "NRestarts"], timeout=5)
        count = (nrestarts.strip().split("=")[-1]
                 if nrestarts and "=" in nrestarts else "?")
        crash.append(f"{unit} (restarts: {count})")
    if crash:
      res.add("Systemd crash loops", "FAIL",
          f"{len(crash)} unit(s) stuck in auto-restart: {', '.join(crash)}",
          "systemctl --user status <unit> && journalctl --user -u <unit> -n 50 — "
          "likely port conflict or bad ExecStart; disable + remove the duplicate unit")
    else:
      res.add("Systemd crash loops", "PASS", "no units in auto-restart loop")


# ── Doubled product tokens (double-sweep residue) ──
# A rename that landed as TWO sequential sweeps doubles the product token in
# any name that was already compound: sweeping `hermes-cortex` -> `steadfaste-fleet`
# and then `cortex` -> `fleet` rewrites the legacy bus unit name into one that
# carries the product token TWICE. A SINGLE sweep can never produce a repeated
# token, so ANY hit is residue — repair it to the SINGLE name (the token is the
# product, not a prefix) and confirm the repair against the LIVE surface
# (`systemctl --user list-units`, the cron list), never against the doc that
# named it: a doctor's expected-unit list can carry a doubled name indefinitely,
# so the unit it names does not exist and the check silently stops covering it.
#
# Surfaces scanned: the deployed tree's live artifacts, the user unit files
# (names AND contents) and the cron job names.
# Surfaces NOT scanned, named here so the coverage is checkable: dated records
# and backups (any path carrying archive/backup/record/history), and `skills/` —
# a skill that TEACHES this mangle class must keep the doubled spelling it warns
# about, so it is excluded rather than "fixed".
_DOUBLED_TOKEN_RE = re.compile(
    r"fleet[-_.]fleet|cortex[-_.]cortex|mycortex[-_.]mycortex"
    r"|steadfaste[-_.]steadfaste|hermes[-_.]hermes")
_DOUBLED_TOKEN_SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", "venv", ".venv", "state", "skills",
    "evidence", "logs", "older", "artifacts",
    # `data/` is the loop-governance runtime store (event jsonl ledgers, cycle
    # archives, the governance DB). A PAST cycle's task_id can itself be a
    # doubled name — measured in data/loop-events/*.jsonl — and an append-only
    # ledger must not be rewritten to satisfy a lint: the store records what ran,
    # it does not name anything live.
    "data",
})
_DOUBLED_TOKEN_SKIP_SUBSTRINGS = ("archive", "backup", "record", "history")
_DOUBLED_TOKEN_SKIP_SUFFIXES = frozenset({
    ".pyc", ".pyo", ".so", ".whl", ".gz", ".zip", ".bak", ".png", ".jpg",
    ".jpeg", ".webp", ".pdf", ".sqlite", ".db",
})
_DOUBLED_TOKEN_MAX_BYTES = 512_000


def _doubled_token_path_skipped(parts) -> bool:
  """True when any path segment is a records/backup dir this check must not read."""
  for part in parts:
    low = part.lower()
    if low in _DOUBLED_TOKEN_SKIP_DIRS:
      return True
    if any(tok in low for tok in _DOUBLED_TOKEN_SKIP_SUBSTRINGS):
      return True
  return False


def check_doubled_tokens(res: "Results") -> None:
  """Doubled product tokens — residue of a rename that landed as two sweeps.

  A single sweep cannot produce a repeated token, so any hit is residue of the
  two-sweep shape (product rename, then component rename). Repair to the single
  name: the token is the product, not a prefix.
  """
  hits: list = []
  surfaces: list = []
  unverified: list = []

  if FLEET_DEPLOY_HOME.is_dir():
    surfaces.append(str(FLEET_DEPLOY_HOME))
    for p in FLEET_DEPLOY_HOME.rglob("*"):
      try:
        rel = p.relative_to(FLEET_DEPLOY_HOME)
      except ValueError:
        continue
      if _doubled_token_path_skipped(rel.parts):
        continue
      if p.is_symlink() or not p.is_file():
        continue
      if p.suffix.lower() in _DOUBLED_TOKEN_SKIP_SUFFIXES:
        continue
      if _DOUBLED_TOKEN_RE.search(p.name):
        hits.append(f"{rel} (filename)")
      try:
        if p.stat().st_size > _DOUBLED_TOKEN_MAX_BYTES:
          continue
        for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
          if _DOUBLED_TOKEN_RE.search(line):
            hits.append(f"{rel}:{i}: {line.strip()[:120]}")
      except OSError:
        continue
  else:
    unverified.append("deployed tree missing")

  unit_dir = HOME / ".config" / "systemd" / "user"
  if IS_LINUX:
    if unit_dir.is_dir():
      surfaces.append(str(unit_dir))
      for p in sorted(unit_dir.rglob("*")):
        if _DOUBLED_TOKEN_RE.search(p.name):
          hits.append(f"{p.name} (unit filename)")
        if p.is_symlink() or not p.is_file():
          continue
        if p.suffix.lower() not in {".service", ".timer", ".socket", ".target", ".conf"}:
          continue
        try:
          for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if _DOUBLED_TOKEN_RE.search(line):
              hits.append(f"{p.name}:{i}: {line.strip()[:120]}")
        except OSError:
          continue
    else:
      unverified.append("unit dir missing")

  if JOBS_FILE.is_file():
    surfaces.append(str(JOBS_FILE))
    try:
      blob = json.loads(JOBS_FILE.read_text(errors="replace"))
      jobs = blob if isinstance(blob, list) else (blob.get("jobs") or [])
      for j in jobs:
        if not isinstance(j, dict):
          continue
        for key in ("name", "id", "job_id"):
          val = str(j.get(key) or "")
          if val and _DOUBLED_TOKEN_RE.search(val):
            hits.append(f"cron job {val!r}")
    except (OSError, ValueError, AttributeError) as e:
      unverified.append(f"cron names unreadable ({type(e).__name__})")
  else:
    unverified.append("jobs file missing")

  # Fail closed: a clean grep over nothing is not a pass (SOUL 12).
  if not surfaces:
    res.add("Doubled tokens", "WARN",
        "no surface could be scanned — CANNOT VERIFY "
        f"({'; '.join(unverified) or 'no surfaces found'})",
        "Check FLEET_DEPLOY_HOME, ~/.config/systemd/user and the cron jobs file exist")
    return

  note = f" (unverified: {'; '.join(unverified)})" if unverified else ""
  if hits:
    shown = "; ".join(hits[:5])
    more = f"  (+{len(hits) - 5} more)" if len(hits) > 5 else ""
    res.add("Doubled tokens", "FAIL",
        f"{len(hits)} doubled product token(s) — two-sweep residue: {shown}{more}{note}",
        "Repair each to the SINGLE name (the token is the product, not a prefix), "
        "confirm against the live surface (systemctl --user list-units / the cron "
        "list), then re-run the doctor")
  else:
    res.add("Doubled tokens", "PASS",
        f"no doubled product token across {len(surfaces)} surface(s){note}")


def check_config(res):
  """6. Config consistency: steadfaste-fleet.env var cross-reference."""
  env_path = FLEET_ENV if FLEET_ENV.exists() else LEGACY_MODELS_ENV
  if not env_path.exists():
    res.add("Config (steadfaste-fleet.env)", "WARN", "Not found",
        "Create ~/steadfaste-fleet/.env with env vars")
    return

  text = env_path.read_text()
  defined = {}
  for line in text.split("\n"):
    line = line.strip()
    if not line or line.startswith("#"):
      continue
    m = re.match(r"^(?:export\s+)?(\w+)=(.*)", line)
    if m:
      defined[m.group(1)] = line

  if not defined:
    res.add("Config (steadfaste-fleet.env)", "WARN", "File exists but no exports defined",
        "Add JUDGE_MODEL, EMBEDDING_MODEL etc.")
    return

  consumers_by_var = find_script_consumers()
  for var, consumer_names in consumers_by_var.items():
    if var not in defined:
      res.add(f"Config ({var})", "WARN", f"Not defined in steadfaste-fleet.env",
          f"Add: export {var}=<model-name> to ~/steadfaste-fleet/.env")
    else:
      if consumer_names:
        res.add(f"Config ({var})", "PASS", f"defined, {len(consumer_names)} consumer(s) found")
      else:
        res.add(f"Config ({var})", "INFO", f"defined but zero consumer scripts reference it")


def nginx_probe_allowlist_verdict(zone_defs_path):
  """Judge the fleet-probe allowlist in a hermes-zone-defs.conf.

  Returns (status, detail, remedy). PURE: takes the path, reads no globals, so
  every branch is directly testable.

  Why this exists: the xx007 health server block keeps deliberately tight limits
  (`limit_conn conn_limit 10` + `limit_req zone=general burst=10 nodelay`) as the
  public DDoS ceiling, and the fleet is meant to bypass them via the
  `geo $limit_bypass` allowlist (an empty limit-zone key => nginx applies no
  limit). When that allowlist is not deployed the zones stay keyed on
  `$binary_remote_addr`, so the fleet's OWN health probes are throttled: they
  queue past the probe's 8 s urlopen timeout and the watchdog reads the peer as
  "unreachable" while it is answering — the false failover-alarm class
  (Luke 2026-11-25). fleet-update's deploy_nginx_configs() cannot apply this
  itself (it needs root for /etc/nginx) and only PRINTS the sudo command, so
  without this guardrail the stale state stays invisible indefinitely. The file
  is world-readable, so the check needs no sudo.

  See docs/runbooks/health-throttle-false-unreachable.md.
  """
  p = Path(zone_defs_path)
  try:
    if not p.exists():
      return ("INFO",
          f"{p} not present — skipping (host is not using the fleet nginx template)",
          "")
    if not p.is_file():
      return ("WARN",
          f"{p} exists but is not a regular file — the probe allowlist cannot be judged",
          "Remove the obstructing path so the nginx template can be verified")
  except OSError as e:
    return ("WARN",
        f"cannot stat {p}: {type(e).__name__} — fleet-probe throttling cannot be ruled out",
        "Fix the filesystem error so the throttle guardrail can be verified")
  try:
    text = p.read_text()
  except OSError as e:
    return ("WARN",
        f"cannot read {p}: {type(e).__name__} — fleet-probe throttling cannot be ruled out",
        "Fix readability so the throttle guardrail can be verified")
  if "geo $limit_bypass" in text and "$limit_bypass" in text:
    return ("PASS",
        "geo $limit_bypass present — fleet health probes bypass the health-block limits",
        "")
  return ("WARN",
      "limit zones keyed on $binary_remote_addr (no geo $limit_bypass) — fleet "
      "health probes are rate/conn limited and can read as unreachable",
      "Apply the repo template (needs root): sudo cp "
      f"{FLEET_REPO}/ops/install/deploy/nginx/hermes-zone-defs.conf {p} && "
      "sudo nginx -t && sudo systemctl restart nginx "
      "(restart, NOT reload — a limit-zone KEY change is refused by reload)")


def _nginx_path_resolves(p):
    """True when the path RESOLVES; EACCES counts as present, not missing.

    gisu 2026-12-01 (cisnet03): the probe used to be ``Path(p).exists()``,
    which swallows PermissionError into False (pathlib catches OSError
    internally), so a cert under a 0700 root-owned dir (e.g.
    /etc/letsencrypt/live/<site>/fullchain.pem) read as MISSING for a
    non-root agent — the doctor FAILed valid certs while `certbot
    certificates` and `sudo -n nginx -t` both passed. stat() raises
    PermissionError for EACCES and FileNotFoundError for a genuine absence,
    so the two are told apart: unreadable-but-present must not read as
    missing.
    """
    try:
        Path(p).stat()
        return True
    except PermissionError:
        return True      # exists, but this user cannot read it — present
    except OSError:      # FileNotFoundError / NotADirectoryError — absent
        return False


def _nginx_path_info(p):
    """One-word status for the PASS detail; EACCES gets its own label."""
    try:
        Path(p).stat()
        return "exists"
    except PermissionError:
        return "exists (root-owned, not readable by this user)"
    except OSError:
        return "missing"


def host_serves_http(env_file=None):
  """False when this host declares it serves no HTTP (a dev box with no server).

  Declared as FLEET_SERVES_HTTP=0 (also false/no/off) in ~/.steadfaste-fleet/agent.env or the
  environment (operator 2026-12-18: titus has no server, so the nginx checks are not meaningful
  there). Absent means "yes": a real server host keeps every nginx check. It gates ONLY the nginx
  checks; it grants no role or authority (see fleet_lib.identity.agent_role).
  """
  raw = os.environ.get("FLEET_SERVES_HTTP")
  if raw is None:
    path = env_file or (FLEET_DEPLOY_HOME / "agent.env")
    try:
      for line in Path(path).read_text(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("FLEET_SERVES_HTTP="):
          raw = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
      pass
  return str(raw if raw is not None else "1").strip().lower() not in ("0", "false", "no", "off")


def check_nginx(res):
  """7. Nginx config: file exists, htpasswd, agent-card, SSL certs, syntax."""
  if not host_serves_http():
    res.add("Nginx config", "INFO",
            "host declares FLEET_SERVES_HTTP=0 (no server on this host) — nginx checks skipped")
    return

  def _path_ok(p):
    return _nginx_path_resolves(p)

  def _path_info(p):
    return _nginx_path_info(p)

  nginx_brew_dir = None
  config_dir = None
  available_dir = None
  htpasswd_expected = None

  if IS_MAC:
    if os.uname().machine == "arm64":
      nginx_brew_dir = Path("/opt/homebrew/etc/nginx")
    else:
      nginx_brew_dir = Path("/usr/local/etc/nginx")
    config_dir = nginx_brew_dir / "servers"
    available_dir = config_dir
    htpasswd_expected = nginx_brew_dir / ".htpasswd"
  elif IS_LINUX:
    nginx_brew_dir = Path("/etc/nginx")
    config_dir = nginx_brew_dir / "sites-enabled"
    available_dir = nginx_brew_dir / "sites-available"
    htpasswd_expected = nginx_brew_dir / ".hermes-htpasswd"
  else:
    res.add("Nginx config", "INFO", "Unsupported OS — skipping nginx checks")
    return

  if not nginx_brew_dir or not nginx_brew_dir.is_dir():
    res.add("Nginx config", "INFO", "nginx not installed — skipping checks")
    return

  conf_available = available_dir / "hermes-services.conf"
  if not conf_available.is_file():
    res.add("Nginx config", "FAIL", f"not found at {conf_available}",
        "Run: sudo ops/install/deploy/nginx/install-nginx-full.sh")
    return
  res.add("Nginx config", "PASS", f"found at {conf_available}")

  try:
    text = conf_available.read_text()
  except OSError as e:
    res.add("Nginx config content", "WARN",
        f"cannot read {conf_available}: {type(e).__name__} — its content was not checked",
        "Run the doctor as a user that can read the nginx config")
    return

  placeholders = [
    "__HTPASSWD_FILE__", "__NGINX_CONFIG_DIR__", "__NGINX_LOG_DIR__",
    "__FLEET_USER_HOME__", "__SSL_CERT__", "__SSL_CERT_KEY__",
  ]
  found_placeholders = [p for p in placeholders if p in text]
  if found_placeholders:
    res.add("Nginx placeholders", "FAIL",
        f"unsubstituted: {', '.join(found_placeholders)}",
        "Run: fleet-update.sh or hermes-services-apply.py")

  htpasswd_path = None
  for line in text.split("\n"):
    m = re.search(r"auth_basic_user_file\s+(\S+?);?\s*$", line)
    if m:
      htpasswd_path = m.group(1).rstrip(";")
      break

  if htpasswd_path:
    p = Path(htpasswd_path)
    if _path_ok(htpasswd_path):
      res.add("Nginx htpasswd", "PASS", f"{htpasswd_path} {_path_info(htpasswd_path)}")
    elif _path_ok(str(htpasswd_expected)):
      res.add("Nginx htpasswd", "FAIL",
          f"config points to '{htpasswd_path}' (not found) — expected '{htpasswd_expected}'",
          f"Re-deploy: fleet-update.sh ")
    else:
      res.add("Nginx htpasswd", "FAIL",
          f"not found at '{htpasswd_path}' (and expected '{htpasswd_expected}' also missing)",
          "Run: sudo htpasswd -c /etc/nginx/.hermes-htpasswd <user>")
  else:
    res.add("Nginx htpasswd", "INFO", "no auth_basic_user_file in config")

  seen_cards = set()
  agent_card_found = 0
  agent_card_missing = 0
  for line in text.split("\n"):
    m = re.search(r"alias\s+(\S+?/agent-card\.json)", line)
    if m:
      card_path = m.group(1).rstrip(";")
      if card_path in seen_cards:
        continue
      seen_cards.add(card_path)
      if _path_ok(card_path):
        agent_card_found += 1
      else:
        agent_card_missing += 1
        res.add("Nginx agent-card", "FAIL",
            f"not found at '{card_path}'",
            "Run: fleet-update.sh  OR generate agent card in that directory")

  if agent_card_found > 0 and agent_card_missing == 0:
    res.add("Nginx agent-card", "PASS", f"{agent_card_found} agent card alias(es) resolve")

  seen_certs = set()
  cert_found = 0
  cert_missing = 0
  for line in text.split("\n"):
    m = re.search(r"ssl_certificate(?:_key)?\s+(\S+?);?\s*$", line)
    if m:
      raw = m.group(1).rstrip(";")
      if raw in seen_certs or "__SSL_CERT" in raw:
        continue
      seen_certs.add(raw)
      if _path_ok(raw):
        cert_found += 1
      else:
        cert_missing += 1
        label = "SSL cert" if "key" not in m.group(0) else "SSL key"
        res.add(f"Nginx {label}", "FAIL",
            f"not found at '{raw}'",
            "Renew cert: sudo certbot renew OR set FLEET_SSL_CERT_PATH env var")

  if "__SSL_CERT__" not in text and cert_found > 0 and cert_missing == 0:
    res.add("Nginx SSL certs", "PASS", f"{len(seen_certs)} cert path(s) resolve")

  # Fleet-probe throttle guardrail (Luke 2026-11-25): the health block's tight
  # limits are bypassed only when hermes-zone-defs.conf carries the
  # `geo $limit_bypass` allowlist. Without it the fleet's own probes are
  # throttled and read as "unreachable" — the false failover-alarm class.
  _status, _detail, _remedy = nginx_probe_allowlist_verdict(
      nginx_brew_dir / "hermes-zone-defs.conf")
  res.add("Nginx probe allowlist", _status, _detail, _remedy)

  # nginx -t syntax check
  if nginx_available():
    if os.geteuid() == 0:
      out, code = run(["nginx", "-t"], timeout=10)
    elif run(["which", "sudo"], timeout=5)[0]:
      r = subprocess.run(
        ["sudo", "nginx", "-t"], capture_output=True, text=True, timeout=15
      )
      out, code = r.stdout.strip(), r.returncode
      if code != 0 and (
        "a terminal is required" in r.stderr.lower()
        or "a terminal is required" in r.stdout.lower()
      ):
        out, code = run(["nginx", "-t"], timeout=10)
    else:
      res.add("Nginx syntax", "INFO", "not root and no sudo — skipping syntax check")
      return
    if code == 0:
      res.add("Nginx syntax", "PASS", "config valid (nginx -t)")
    else:
      lines = [
        l for l in out.split("\n")
        if "test failed" in l.lower() or "error" in l.lower()
      ][:3]
      detail = "; ".join(lines) if lines else "syntax error"
      res.add("Nginx syntax", "FAIL", detail, "Check: sudo nginx -t")


def nginx_available():
  """Check if nginx binary is on PATH."""
  out, _ = run(["which", "nginx"], timeout=5)
  return bool(out.strip())


# ── Blocked-IP false-positive guard (2026-12-08 incident fix) ────────────────
# The nginx threat pipeline permanently blocked the operator's own IP
# (2026-12-08 incident) because a single fail2ban ban was treated as a
# permanent block. This check fails when /etc/nginx/blocked_ips.conf still
# contains an IP that is either in the manual allowlist
# (allow-ips-manual.conf) or has a successful SSH login in auth.log — i.e. a
# legitimate user. The allowlist is parsed by the SHARED fleet_security_lib
# parser (the same one the pipeline, scanner, classifier and
# fix-blocked-ips.py use), so this check can never disagree with the
# deploy-time strip logic. The PASS/FAIL contract is pinned by
# tests/test_fleet_doctor_blocked_ip_false_positives.py
# (test_allowlisted_blocked_ip_fails, test_ssh_login_blocked_ip_fails), and
# the loader's sys.modules registration by
# test_shared_allowlist_loader_registers_module_before_exec.

def _read_allow_entries_shared(allow_file):
  """Return allow entries via fleet_security_lib; [] when unavailable/empty.

  Prefers the deployed copy of the shared library, then the repo copy. A host
  where neither exists (or the file is unreadable) yields [] — the check then
  still reports blocked IPs, just without the allowlist axis.
  """
  import importlib.util
  candidates = [
      # Sibling of this file (works in the repo tree AND the deployed tree,
      # where fleet_doctor/ lives next to fleet_security_lib.py under scripts/).
      Path(__file__).resolve().parent.parent / "fleet_security_lib.py",
      Path(FLEET_DEPLOY_HOME) / "scripts" / "fleet_security_lib.py",
      FLEET_REPO / "ops" / "scripts" / "manage" / "fleet_security_lib.py",
  ]
  for cand in candidates:
    if not cand.is_file():
      continue
    try:
      spec = importlib.util.spec_from_file_location("fleet_security_lib", cand)
      if spec is None or spec.loader is None:
        continue
      mod = importlib.util.module_from_spec(spec)
      # Register BEFORE exec_module: the module's dataclasses resolve their
      # __module__ against sys.modules at class-creation time (Python 3.14),
      # and an unregistered module crashes with AttributeError, which the
      # except below would silently swallow into an EMPTY allowlist.
      sys.modules["fleet_security_lib"] = mod
      spec.loader.exec_module(mod)
      return mod.read_allow_entries(str(allow_file))
    except Exception:
      continue
  return []


def _blocked_conf_ips(blocked_conf):
  """Public IPs currently denied by blocked_ips.conf (deny lines only)."""
  ips = []
  try:
    with open(blocked_conf, encoding="utf-8", errors="replace") as fh:
      for line in fh:
        m = re.match(r"\s*deny\s+([0-9.]+);", line)
        if m:
          ips.append(m.group(1))
  except OSError:
    return None  # unreadable/absent — caller decides the verdict
  return ips


def _ssh_login_ips(auth_log):
  """IPs with a successful sshd login (Accepted publickey|password)."""
  out = set()
  try:
    with open(auth_log, encoding="utf-8", errors="replace") as fh:
      for line in fh:
        if "Accepted" not in line:
          continue
        m = re.search(r"Accepted\s+(?:publickey|password)\s+for\s+\S+\s+from\s+([0-9.]+)", line)
        if m:
          out.add(m.group(1))
  except OSError:
    return None
  return out


def blocked_ip_false_positive_verdict(blocked_conf, allow_file, auth_log):
  """Verdict for the blocked-IP false-positive check.

  Returns (status, detail, remedy):
    PASS  — no blocked IP is allow-listed or has a successful SSH login
    FAIL  — at least one blocked IP is a false positive (named)
    WARN  — evidence unreadable (auth.log or blocked_ips.conf unreadable)
    INFO  — blocked_ips.conf absent (host not running the fleet nginx blocklist)
  """
  if not Path(blocked_conf).is_file():
    return ("INFO", f"{blocked_conf} not present — no fleet blocklist deployed", "")
  ips = _blocked_conf_ips(blocked_conf)
  if ips is None:
    return ("WARN", f"{blocked_conf} unreadable — cannot verify blocked IPs",
            f"Run: sudo ls -l {blocked_conf}")
  if not ips:
    return ("PASS", "no denied IPs in blocked_ips.conf", "")

  allow_entries = _read_allow_entries_shared(allow_file)
  allowlisted = [ip for ip in ips if is_in_entries(ip, allow_entries)]

  ssh_ips = _ssh_login_ips(auth_log)
  if ssh_ips is None:
    # auth.log is root-only on most hosts; without it the SSH axis is
    # unverifiable, but the allowlist axis still counts.
    bad = allowlisted
    if bad:
      return ("FAIL",
              f"blocked but allow-listed: {', '.join(bad)}",
              f"Remove from {blocked_conf} and blocked_ips.add; keep in {allow_file}")
    return ("WARN",
            f"{auth_log} unreadable — SSH-login axis not verified",
            f"Run: sudo zgrep -h Accepted {auth_log}*")

  ssh_hits = [ip for ip in ips if ip in ssh_ips]
  bad = sorted(set(allowlisted + ssh_hits))
  if bad:
    reasons = []
    for ip in bad:
      bits = []
      if ip in allowlisted:
        bits.append("allow-listed")
      if ssh_ips and ip in ssh_ips:
        bits.append("successful SSH login")
      reasons.append(f"{ip} ({' + '.join(bits)})")
    return ("FAIL",
            "blocked IPs with legitimate-user evidence: " + "; ".join(reasons),
            f"Remove from {blocked_conf} and the repo blocked_ips.add; keep in {allow_file}")
  return ("PASS", f"{len(ips)} blocked IPs carry no legitimate-user evidence", "")


def is_in_entries(ip, allow_entries):
  """True when ip is exactly listed or inside an allowed CIDR (pure helper)."""
  try:
    addr = __import__("ipaddress").ip_address(ip)
  except ValueError:
    return False
  for entry in allow_entries:
    if "/" in entry:
      try:
        if addr in __import__("ipaddress").ip_network(entry, strict=False):
          return True
      except ValueError:
        continue
    elif entry == ip:
      return True
  return False


def _blocked_conf_default_path() -> str:
    """Resolve the fleet nginx config dir like check_nginx does (macOS vs Linux)."""
    if IS_MAC:
        if os.uname().machine == "arm64":
            return "/opt/homebrew/etc/nginx/blocked_ips.conf"
        return "/usr/local/etc/nginx/blocked_ips.conf"
    return "/etc/nginx/blocked_ips.conf"


def check_blocked_ip_false_positives(res, blocked_conf=None, allow_file=None, auth_log=None):
  """8b. Blocked-IP false-positive guard: no allow-listed / SSH-login IPs.

  Defaults read the live host paths (platform-resolved like check_nginx);
  tests pass tmp_path fixtures.
  """
  status, detail, fix = blocked_ip_false_positive_verdict(
      str(blocked_conf or Path(_blocked_conf_default_path())),
      str(allow_file or Path("/etc/nginx/allow-ips-manual.conf")),
      str(auth_log or Path("/var/log/auth.log")),
  )
  res.add("Blocked-IP false positives", status, detail, fix)


def _check_enforcer_permissions(res, plugin_dir, hooks_dir):
  """Check that enforcement files have expected restrictive permissions."""
  checks = [
    ("Plugin __init__.py", plugin_dir / "__init__.py", 0o444),
    ("Pre-commit hook script", hooks_dir / "pre-commit", 0o555),
    ("Pre-push hook script", hooks_dir / "pre-push", 0o555),
    ("Post-commit hook script", hooks_dir / "post-commit", 0o555),
  ]
  for label, path, want in checks:
    if not path.exists() or path.is_symlink():
      continue # symlinks have different perms — skip
    try:
      have = path.stat().st_mode & 0o777
      if have == want:
        res.add(f"Perms: {label}", "PASS", f"{oct(want)}")
      else:
        # Check if file has chattr +i — if immutable, permissions
        # are irrelevant (chattr +i is stronger than 0o444 alone)
        is_immutable = None
        try:
          if is_file_immutable(path):
            is_immutable = True
        except (subprocess.TimeoutExpired, OSError, IndexError) as e:
          res.add(f"Perms: {label}", "WARN",
              f"cannot verify immutability ({type(e).__name__})",
              immutable_remediation(path))
        if is_immutable:
          res.add(f"Perms: {label}", "PASS",
              f"{oct(have)} (+ chattr +i) — immutable trumps")
        else:
          res.add(f"Perms: {label}", "WARN",
              f"expected {oct(want)}, got {oct(have)}",
              f"Fix: chmod {oct(want)[2:]} {path}")
    except OSError as e:
      res.add(f"Perms: {label}", "WARN",
          f"cannot stat {path}: {type(e).__name__}: {e}",
          "Fix the filesystem error so the permission check covers this file")


def _check_enforcer_immutability(res, plugin_dir, hooks_dir):
  """Check that critical enforcement files have the immutable (chattr +i) flag."""
  targets = [
    plugin_dir / "__init__.py",
    hooks_dir / "pre-commit",
    hooks_dir / "pre-push",
    hooks_dir / "post-commit",
    hooks_dir / "post-push",
    hooks_dir / "post-merge",
    FLEET_DEPLOY_HOME / "tools/loop-governance/loop-gov-mcp.py",
    FLEET_DEPLOY_HOME / "scripts/hermes-plugin-lock",
  ]
  # P1-A hardening (2026-07-31): the hooks DIRECTORY itself must be immutable
  # (symlink-swap guard — hooks/pre-commit is a symlink; without dir +i an
  # attacker can rm the symlink and re-point it at an arbitrary script).
  targets.append(hooks_dir)
  for path in targets:
    if not path.exists():
      continue
    # Resolve symlinks — the immutable flag is on the target file
    real_path = path.resolve() if path.is_symlink() else path
    try:
      if is_file_immutable(real_path):
        res.add(f"Immutable: {path.name}", "PASS",
            "immutable flag set")
      else:
        res.add(f"Immutable: {path.name}", "FAIL",
            "immutable flag not set — enforcement file is modifiable",
            f"Fix: {immutable_remediation(real_path)}")
    except (subprocess.TimeoutExpired, OSError, IndexError) as e:
      res.add(f"Immutable: {path.name}", "WARN",
          f"immutability probe failed ({type(e).__name__}) — unverifiable",
          "Fix the filesystem error so the immutability check covers this enforcement file")


def _check_plugin_lock_helper(res):
  """Check that the plugin lock helper (hermes-plugin-lock) is deployed and functional.
  Linux:  /usr/local/sbin/hermes-plugin-lock + sudo -n (needs sudoers entry)
  macOS:  /usr/local/bin/hermes-plugin-lock  + direct run (chflags uchg, no root)
  """
  import platform as _platform
  _is_macos = _platform.system() == "Darwin"
  helper_path = Path("/usr/local/sbin/hermes-plugin-lock")
  deploy_path = "/usr/local/sbin"
  if _is_macos:
    helper_path = Path("/usr/local/bin/hermes-plugin-lock")
    deploy_path = "/usr/local/bin"

  # ── Helper binary exists and is executable ──
  if not helper_path.exists():
    res.add("Plugin lock helper", "FAIL",
        f"hermes-plugin-lock not found at {helper_path}",
        f"Run: fleet-update.sh (deploys to {deploy_path}/)")
    return
  if not os.access(str(helper_path), os.X_OK):
    res.add("Plugin lock helper", "FAIL",
        f"{helper_path} exists but is not executable",
        f"Fix: sudo chmod 755 {helper_path}")
    return

  # ── Functional test ──
  # Linux: sudo -n hermes-plugin-lock status (proves sudoers entry + helper)
  # macOS: hermes-plugin-lock status      (chflags uchg, no root needed)
  try:
    cmd = ["sudo", "-n", str(helper_path), "status"]
    if _is_macos:
      cmd = [str(helper_path), "status"]
    result = subprocess.run(
      cmd, capture_output=True, text=True, timeout=5,
    )
    if result.returncode == 0:
      res.add("Plugin lock helper", "PASS",
          f"helper OK ({result.stdout.strip()[:60]})")
    else:
      fix = f"Deploy helper via fleet-update.sh"
      if not _is_macos:
        fix = ("Add sudoers entry: echo '$(whoami) ALL=(root) NOPASSWD: "
            f"{helper_path}' | sudo tee /etc/sudoers.d/hermes")
      res.add("Plugin lock helper", "FAIL",
          f"hermes-plugin-lock status exited {result.returncode}: {result.stderr.strip()[:60]}",
          fix)
  except (subprocess.TimeoutExpired, OSError) as e:
    res.add("Plugin lock helper", "FAIL",
        f"hermes-plugin-lock status failed: {e}",
        "Check helper binary and deploy via fleet-update.sh")


def _check_fix_blocked_ips_root_copy(res):
  """Check the root-owned immutable copy of fix-blocked-ips.py.

  P1-A hardening (2026-07-31): the sudoers NOPASSWD target for the blocked-IP
  generator is a root-owned immutable copy at /usr/local/sbin (Linux) or
  /usr/local/bin (macOS), NOT the user-writable repo working tree. That copy
  is deliberately NOT owned by fleet-update.sh — it only updates via
  deploy-fix-blocked-ips.sh (sudo). If it goes stale, the nginx-threat-pipeline
  commits+pushes new blocked IPs but never applies them to nginx — silently.

  Observed 2026-08-05: root copy from Jul 31 had a repo_dir() bug under sudo
  (env_reset sets HOME=/root), deploy step failed on EVERY run for 5 days,
  repo grew to 18353 lines while live nginx had only 17287 deny rules.
  No doctor check caught it. This check closes that gap.
  """
  import platform as _platform
  import hashlib as _hl
  _is_macos = _platform.system() == "Darwin"
  root_path = Path("/usr/local/sbin/fix-blocked-ips.py")
  if _is_macos:
    root_path = Path("/usr/local/bin/fix-blocked-ips.py")
  src = FLEET_REPO / "ops" / "install" / "deploy" / "nginx" / "fix-blocked-ips.py"
  install_hint = (f"Run: sudo bash {FLEET_REPO}/ops/install/deploy/nginx/"
                  f"deploy-fix-blocked-ips.sh")

  if not src.exists():
    res.add("Blocked-IPs root copy", "SKIP", "repo source missing")
    return

  # Only meaningful where the blocked-IP pipeline actually runs. Hosts
  # without nginx (e.g. push-only macOS agents like Titus) never deploy
  # blocked_ips.conf — a missing root copy there is expected, not an error.
  # Mirrors check_nginx's "nginx not installed — skipping" gate.
  out, _ = run(["which", "nginx"], timeout=5)
  if not out.strip():
    res.add("Blocked-IPs root copy", "SKIP",
        "nginx not installed — blocked-IP pipeline does not run here")
    return

  # ── Root copy exists ──
  if not root_path.exists():
    res.add("Blocked-IPs root copy", "FAIL",
        f"root-owned copy missing at {root_path}",
        install_hint)
    return

  # ── Content matches repo source (direct install, no SOURCE header) ──
  try:
    root_md5 = _hl.md5(root_path.read_bytes()).hexdigest()
    src_md5 = _hl.md5(src.read_bytes()).hexdigest()
  except OSError as e:
    res.add("Blocked-IPs root copy", "WARN",
        f"cannot read root copy for comparison: {e}")
    return
  if root_md5 != src_md5:
    res.add("Blocked-IPs root copy", "FAIL",
        f"{root_path} differs from repo source (stale deploy)",
        install_hint)
    return
  res.add("Blocked-IPs root copy", "PASS",
      "root copy present and matches repo source")

  # ── Immutable (chattr +i / chflags uchg) ──
  # Cross-platform probe: Linux lsattr 'i', macOS `ls -lO` uchg. A check
  # that cannot verify must warn, not silently pass (P12).
  try:
    if is_file_immutable(root_path):
      res.add("Blocked-IPs root copy immutable", "PASS", "immutable flag set")
    else:
      res.add("Blocked-IPs root copy immutable", "FAIL",
          "immutable flag not set — root copy is modifiable",
          f"Fix: {immutable_remediation(root_path)}")
  except (subprocess.TimeoutExpired, OSError, IndexError) as e:
    res.add("Blocked-IPs root copy immutable", "WARN",
        f"could not verify immutable flag ({type(e).__name__}: {e})",
        immutable_remediation(root_path))


# ── Governance lock naming + liveness ───────────────────────────────────────
# Two questions, deliberately kept separate because one of them gates a
# DESTRUCTIVE remedy (`rm -f`).
#
# 1. NAMING — is this the id of a real session, or a hand-written slug? The id
#    namespace is wider than it once looked; every form below is CURRENT:
#      * Hermes timestamp id     20260725_164953_750cbfe2
#      * cron/background id      cron_<hash>_20260731_120022
#      * non-Hermes per-repo id  sess_<hex>   (state/.session-<slug>.id)
#      * Hermes local state id   local-<sha256>, minted by the runtime's
#        state-key module (`'local-' + sha256(identity).hexdigest()`), and used
#        as a session key in loop-governance.db and the skills-* stores.
#    Anything else is a descriptive slug (`.governance-fix-auth-bug.json`) and
#    IS legacy. Omitting `local-` from this list made the check call a LIVE
#    session's lock legacy and print `rm -f` for it (2026-11-16).
#
# 2. LIVENESS — a name can never prove the owner is gone. Only a lock whose own
#    heartbeat is older than its own TTL is provably dead; anything unverifiable
#    fails closed and gets NO removal instruction.
_GOVERNANCE_LOCK_TIMESTAMP_RE = re.compile(r"\d{8}_\d{6}")
_GOVERNANCE_LOCK_LOCAL_RE = re.compile(
    r"^\.governance-local-[0-9a-f]{16,}(?:-\d+)?\.json$"
)
_GOVERNANCE_LOCK_DEFAULT_TTL_S = 3600


def governance_lock_id_is_known(filename: str) -> bool:
    """True when a lock filename carries a recognised session-id namespace."""
    return bool(
        _GOVERNANCE_LOCK_TIMESTAMP_RE.search(filename)
        or "sess_" in filename
        or _GOVERNANCE_LOCK_LOCAL_RE.match(filename)
    )


def _lock_owner_is_live(lock_path: Path):
    """(live, detail) from the lock's OWN heartbeat/TTL.

    live is True/False, or None when it cannot be established — the caller must
    treat None as "not proven dead" and withhold any removal remedy.
    """
    try:
        body = json.loads(lock_path.read_text())
    except Exception as exc:  # noqa: BLE001 — any read/parse failure means unverifiable
        return None, f"unreadable ({type(exc).__name__})"
    if not isinstance(body, dict):
        return None, "not a JSON object"
    raw = body.get("heartbeat_at") or body.get("started_at")
    if not raw:
        return None, "no heartbeat_at/started_at field"
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None, f"unparsable timestamp {raw!r}"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    try:
        ttl = int(body.get("ttl_seconds") or _GOVERNANCE_LOCK_DEFAULT_TTL_S)
    except (TypeError, ValueError):
        ttl = _GOVERNANCE_LOCK_DEFAULT_TTL_S
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age < ttl, f"heartbeat {int(age)}s ago, ttl {ttl}s"


def classify_governance_locks(state_dir: Path) -> list:
    """Verdicts for every `.governance-*.json` in a state dir.

    Returns dicts with name/status/detail/fix for the doctor's result store.
    """
    out: list = []
    try:
        locks = sorted(state_dir.glob(".governance-*.json"))
    except OSError:
        return out
    for lock_path in locks:
        if governance_lock_id_is_known(lock_path.name):
            continue
        live, detail = _lock_owner_is_live(lock_path)
        if live is False:
            out.append({
                "name": f"Legacy lock ({lock_path.name})",
                "status": "WARN",
                "detail": f"slug-based naming superseded by session-scoped locks;"
                          f" owner provably gone ({detail})",
                "fix": f"Remove: rm -f {lock_path}",
            })
        else:
            out.append({
                "name": f"Lock naming ({lock_path.name})",
                "status": "WARN",
                "detail": f"unrecognised id namespace and the owner is NOT proven gone"
                          f" ({detail}) — confirm the owning session before touching it",
                "fix": f"Verify the owning session for {lock_path}; do not remove a"
                       f" live lock",
            })
    return out


def _current_repo_slug():
  """Slug (directory name) of the repo being checked, or None when unknown.

  The same value begin_change stamps into loop_cycles.repo_slug. FLEET_DOCTOR_REPO_SLUG
  overrides it (tests, and callers running outside the repo). The git push gate runs the
  doctor from the repo being pushed, so its toplevel is the right answer there.
  """
  forced = os.environ.get("FLEET_DOCTOR_REPO_SLUG", "").strip()
  if forced:
    return forced
  try:
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                         text=True, timeout=10, check=True).stdout.strip()
    return Path(top).name or None
  except (OSError, subprocess.SubprocessError):
    return None


def check_governance(res):
  """7. Governance system: plugin, pre-commit hook, MCP servers, lock files, score-cycle."""
  config_text = read_file(CONFIG_FILE)
  state_dir = FLEET_DEPLOY_HOME / "state"
  hooks_dir = FLEET_DEPLOY_HOME / "hooks"
  global_hooks_path = run_bg(["git", "config", "--global", "core.hooksPath"], timeout=5)

  # ── Governance plugin ──
  plugin_dir = HERMES_HOME / "plugins" / "governance-enforcer"
  plugin_src = FLEET_REPO / "plugins" / "governance-enforcer"
  plugin_enabled = "governance-enforcer" in config_text and "enabled" in config_text

  # ── Legacy enforcer plugin check (2026-08-05) ──
  # The old plugin name 'hermes-governance-enforcer' was renamed to
  # 'governance-enforcer'. A stale copy/symlink left in the plugins dir
  # is dead weight that can shadow the loader or confuse audits — ERROR.
  plugins_dir = HERMES_HOME / "plugins"
  if plugins_dir.exists():
    stale_plugins = [
      p.name for p in plugins_dir.iterdir()
      if "governance" in p.name and p.name != "governance-enforcer"
    ]
    if stale_plugins:
      res.add("Legacy enforcer plugin", "FAIL",
          f"stale legacy enforcer plugin(s) present: {', '.join(stale_plugins)}",
          "REQUIRED: rm -rf " + " ".join(f"{plugins_dir}/{n}" for n in stale_plugins)
          + "  (legacy 'hermes-governance-enforcer' renamed — only governance-enforcer is valid)")
    else:
      res.add("Legacy enforcer plugin", "PASS", "no stale legacy enforcer plugins")

  if plugin_dir.exists() and (plugin_dir / "__init__.py").exists():
    res.add("Governance plugin", "PASS", "installed at ~/.hermes/plugins/governance-enforcer")
    if plugin_dir.is_symlink():
      target = os.readlink(str(plugin_dir))
      if plugin_src.exists() and str(plugin_src) in target:
        res.add("Plugin symlink", "FAIL",
            f"symlinked to {target} — should be a copy for chattr +i safety",
            "Run: fleet-update.sh (converts symlink→copy automatically)")
        # Check for stale __pycache__ — source .py newer than .pyc
        pycache_dir = plugin_src / "__pycache__"
        if pycache_dir.exists():
          stale_count = 0
          for pyc in pycache_dir.glob("*.pyc"):
            py_name = pyc.name.rsplit(".", 2)[0] + ".py"
            py_source = plugin_src / py_name
            if py_source.exists() and pyc.stat().st_mtime < py_source.stat().st_mtime:
              stale_count += 1
          if stale_count:
            res.add("Plugin pycache", "FAIL",
                f"{stale_count} stale .pyc file(s) — source is newer than compiled cache",
                f"REQUIRED: rm -rf {pycache_dir} && /reset (new session)")
          else:
            res.add("Plugin pycache", "PASS", "no stale .pyc files")
      else:
        res.add("Plugin symlink", "WARN",
            f"symlinked to {target} (not ~/steadfaste-fleet/.steadfaste-fleet/... — deploy source is now ops/install/hooks/)",
            "Re-create: ln -sf ~/steadfaste-fleet/plugins/governance-enforcer ~/.hermes/plugins/")
    else:
      deployed_init = plugin_dir / "__init__.py"
      repo_init = plugin_src / "__init__.py"
      if deployed_init.exists() and repo_init.exists():
        deployed_hash = hashlib.sha256(deployed_init.read_bytes()).hexdigest()
        repo_hash = hashlib.sha256(repo_init.read_bytes()).hexdigest()
        if deployed_hash == repo_hash:
          res.add("Plugin content", "PASS", "copy matches repo source")
        else:
          res.add("Plugin content", "FAIL",
              "deployed copy differs from repo — stale after git update",
              "REQUIRED: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
              " (sanctioned deploy path — deploys, relocks, and verifies)")
      else:
        res.add("Plugin content", "WARN",
            "can't compare — source or deployed __init__.py missing")
    # Verify enforcer has survey-before-cron gate (structural feature check)
    try:
      enforcer_init = (plugin_src / "__init__.py").read_text()
      if "SURVEY_MARKER" in enforcer_init:
        res.add("Enforcer survey gate", "PASS", "cronjob(create) requires .cron-survey-done marker")
      else:
        res.add("Enforcer survey gate", "WARN",
            "missing SURVEY_MARKER constant — survey-before-cron gate not active",
            "Pull latest steadfaste-fleet and run fleet-update.sh ")
    except (OSError, PermissionError) as e:
      res.add("Enforcer survey gate", "WARN",
          f"cannot read enforcer plugin to verify survey gate: {type(e).__name__}: {e}",
          "Fix permissions on " + str(plugin_src / "__init__.py") + " or run fleet-update.sh")
  else:
    res.add("Governance plugin", "FAIL", "not installed",
        "Install: ln -sf ~/steadfaste-fleet/plugins/governance-enforcer ~/.hermes/plugins/\n"
        "Then: hermes plugins enable governance-enforcer --allow-tool-override\n"
        "Then: /reset (new session)")

  if plugin_enabled:
    res.add("Plugin config", "PASS", "enabled in config.yaml")
  else:
    res.add("Plugin config", "FAIL" if plugin_dir.exists() else "WARN",
        "not enabled in config.yaml",
        "Run: hermes plugins enable governance-enforcer --allow-tool-override")

  if plugin_src.exists() and (plugin_src / "__init__.py").exists():
    res.add("Plugin source", "PASS", "source in repo at plugins/governance-enforcer")
  else:
    res.add("Plugin source", "FAIL", "source missing in repo",
        "Check: ~/steadfaste-fleet/plugins/governance-enforcer/")

  # ── Host-optional foreign MCP server: the DeepSeek review tool's NAME ──
  # The tool was called `review_experimental_plan` — narrower than what it does (it reviews a
  # memo, a plan, or a results summary). The rename is AUTOMATED by the Pi MCP manager itself,
  # ops/scripts/install/install-pi-mcp.sh, which owns ~/.pi/agent/mcp.json and normalises the
  # registered server's tool name on its add path. This check ASKS it rather than reimplementing
  # the rule: `--check-tools` exits 1 when a registered server is stale, 0 when it is current or
  # no DeepSeek entry exists. ABSENCE IS A PASS — the entry is host-optional and the installer
  # never creates it, so a host without one is not a fault, and a check that failed there would
  # be noise that teaches readers to ignore it.
  _ds_installer = FLEET_REPO / "ops" / "scripts" / "install" / "install-pi-mcp.sh"
  if not _ds_installer.is_file():
    res.add("DeepSeek MCP tool name", "WARN",
        f"COULD NOT VERIFY: {_ds_installer} is missing",
        "Restore ops/scripts/install/install-pi-mcp.sh from the repo "
        "(fleet-update.sh deploys it)")
  else:
    # Verify the VERIFIER before believing it. An exit code is only evidence if the pair that
    # produces it behaves, so the installer's own --self-test runs FIRST (cheap: a temp dir,
    # no live config, nothing written outside it). Trusting a checker that cannot pass its own
    # proof is exactly how a broken check reports a clean host — the failure this whole block
    # exists to avoid.
    #
    # The codes consumed below are the installer's PUBLISHED contract (its Usage block):
    #   0 = current (or no DeepSeek entry: host-optional), 1 = STALE, 2 = COULD NOT VERIFY.
    # That contract is unchanged by this block; the self-test is what makes relying on it
    # legitimate rather than an assumption about a sibling file.
    _ds_st_out, _ds_st_rc = run(["bash", str(_ds_installer), "--self-test"], timeout=120)
    if _ds_st_rc != 0:
      _ds_tail = [l for l in (_ds_st_out or "").splitlines() if l.strip()][-3:]
      res.add("DeepSeek MCP tool name", "WARN",
          "COULD NOT VERIFY: the installer's own --self-test FAILED "
          f"(rc={_ds_st_rc}), so its verdict cannot be trusted — {' | '.join(_ds_tail)[:220]}",
          f"Run: bash {_ds_installer} --self-test and fix the failing assertion")
    else:
      _ds_out, _ds_rc = run(["bash", str(_ds_installer), "--check-tools"], timeout=60)
      _ds_lines = [l for l in (_ds_out or "").splitlines() if l.strip()]
      _ds_detail = _ds_lines[-1].strip() if _ds_lines else f"rc={_ds_rc}"
      if _ds_rc == 0:
        res.add("DeepSeek MCP tool name", "PASS", _ds_detail)
      elif _ds_rc == 1:
        res.add("DeepSeek MCP tool name", "WARN", _ds_detail,
            "Run: bash ~/steadfaste-fleet/ops/scripts/install/install-pi-mcp.sh --fix-tools   "
            "(the doctor's auto-fix runs this too)")
      else:
        # rc!=0 is a RESULT, and rc=124 (timeout) is not the same result as a refusal: say which.
        res.add("DeepSeek MCP tool name", "WARN",
            f"COULD NOT VERIFY (rc={_ds_rc}{' — timed out' if _ds_rc == 124 else ''}): {_ds_detail}",
            "Check that bash can run ops/scripts/install/install-pi-mcp.sh")

  # ── The adversarial REVIEWER's model (CONFIGURATION, not reachability) ──
  # Scope, stated so the name cannot overclaim: this verifies WHICH MODEL the reviewer is
  # CONFIGURED to use, not that the model answers. Reachability is deliberately OUT of scope —
  # a doctor check must not spend an LLM call to learn it, and an unreachable reviewer already
  # fails loudly where it matters: no verdict comes back, so the close review refuses and the
  # lock stays held. The gap this closes is the silent opposite — a reviewer that IS reachable
  # but was quietly downgraded by an env override, which returns verdicts and reports nothing.
  # That failure mode leaves no other trace, which is why configuration is the thing worth
  # reading here.
  # "The default reviewer is the canonical reviewer for all agents" is true in the CODE BY
  # CONSTRUCTION: loop-gov-mcp.py's `_reviewer_model()` and `_light_reviewer_model()` both
  # fall back to REVIEWER_MODEL_DEFAULT (fleet_lib/models.py — the canonical reviewer; the
  # cheaper winner; change it there, not here), and there is deliberately no lighter default
  # constant. What the code cannot guarantee is a host's ENV — setting
  # ADVERSARIAL_REVIEWER_MODEL (or ADVERSARIAL_REVIEW_LIGHT_MODEL) to something cheaper
  # silently downgrades every review on that host, and NOTHING reported it. That is the gap
  # this check closes: the operator's "for all agents" is only true once it is verified per
  # host, not assumed from the constant.
  #
  # The canonical value is READ FROM THE REVIEWER'S OWN SOURCE rather than restated here —
  # a second hardcoded copy is where a check and the code it checks drift apart.
  # DRY (2026-11-13, cycle 8265): the single source is now fleet_lib/models.py
  # (REVIEWER_MODEL_DEFAULT), and every surface (loop-gov-mcp, adversarial-review,
  # deepseek-review-mcp) resolves through it. Read THAT, not the loop-gov literal
  # (which is now an import).
  _rv_source = FLEET_REPO / "ops" / "scripts" / "fleet_lib" / "models.py"
  try:
    # Explicit None check: relying on AttributeError from `.group()` to mean "pattern absent"
    # is the same failure shape as the gates this session has been fixing — it works, but the
    # reason is invisible, and a later refactor that "tidies" the try/except silently turns a
    # missing constant into a crash.
    _rv_m = re.search(r'^REVIEWER_MODEL_DEFAULT\s*=\s*"([^"]+)"',
                      _rv_source.read_text(), re.M)
    if _rv_m is None:
      raise ValueError("REVIEWER_MODEL_DEFAULT is not declared in the source")
    _rv_canonical = _rv_m.group(1)
  except Exception as _rv_err:
    _rv_canonical = None
    res.add("Adversarial reviewer model config", "WARN",
        f"COULD NOT VERIFY: cannot read REVIEWER_MODEL_DEFAULT from {_rv_source.name} "
        f"({type(_rv_err).__name__})",
        "Restore ops/scripts/fleet_lib/models.py from the repo")
  if _rv_canonical:
    def _reviewer_env(_name):
      """The value the REVIEWER resolves for `_name`, and its source.

      Mirrors loop-gov-mcp.py's `_env_value` order — process env, then FLEET_ENV_FILE, then
      ~/steadfaste-fleet/.env, then the deploy root, then the legacy ~/.hermes/.env. Kept in ONE
      small function on purpose: the order is duplicated from the server, so it must be
      readable at a glance and cheap to re-check.
      """
      _v = (os.environ.get(_name) or "").strip()
      if _v:
        return _v, "process env"
      _cands = []
      _explicit = (fleet_env_get("ENV_FILE") or "").strip()
      if _explicit:
        _cands.append(Path(_explicit))
      _repo = (fleet_env_get("REPO") or "").strip()
      _cands.append((Path(_repo) if _repo else Path.home() / "steadfaste-fleet") / ".env")
      _cands.append(Path(fleet_env_get("DEPLOY_HOME",
                                        str(Path.home() / ".steadfaste-fleet"))) / ".env")
      _cands.append(Path.home() / ".hermes" / ".env")
      for _p in _cands:
        try:
          for _line in _p.read_text().splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
              continue
            _k, _, _val = _line.partition("=")
            if _k.strip() == _name:
              return _val.strip().strip('"').strip("'"), str(_p)
        except OSError:
          continue
      return "", ""

    _rv_deep, _rv_deep_src = _reviewer_env("ADVERSARIAL_REVIEWER_MODEL")
    _rv_light, _rv_light_src = _reviewer_env("ADVERSARIAL_REVIEW_LIGHT_MODEL")
    # An unset name falls through to the canonical constant — that is the DEFAULT, not an
    # absence of configuration, so it counts as canonical.
    _rv_eff_deep = _rv_deep or _rv_canonical
    _rv_eff_light = _rv_light or _rv_canonical
    if _rv_eff_deep == _rv_canonical and _rv_eff_light == _rv_canonical:
      _rv_where = "code default" if not (_rv_deep or _rv_light) else \
          f"explicitly set in {_rv_deep_src or _rv_light_src}"
      res.add("Adversarial reviewer model config", "PASS",
          f"{_rv_canonical} ({_rv_where})")
    else:
      _rv_bad = []
      if _rv_eff_deep != _rv_canonical:
        _rv_bad.append(f"ADVERSARIAL_REVIEWER_MODEL={_rv_eff_deep} in {_rv_deep_src}")
      if _rv_eff_light != _rv_canonical:
        _rv_bad.append(f"ADVERSARIAL_REVIEW_LIGHT_MODEL={_rv_eff_light} in {_rv_light_src}")
      if any("flash" in v.lower() for v in (_rv_eff_deep, _rv_eff_light)):
        _rv_bad.append("a flash-class override is ignored by the reviewer")
      # Deliberately NOT auto-fixed: this is an OPERATOR override in a file that also holds
      # credentials, and quietly rewriting someone's model choice is worse than reporting it.
      res.add("Adversarial reviewer model config", "WARN",
          f"the reviewer is NOT the canonical {_rv_canonical}: " + "; ".join(_rv_bad),
          "Remove the override from that .env (or set it to the canonical model) and "
          "no restart is needed: the gate re-reads the env file on EVERY call "
          "(`_env_value`), so the override is live as soon as the file is edited")

  # ── MCP servers (Hermes) ── only where Hermes's config exists (addendum M3(iii))
  if CONFIG_FILE.is_file():
    _check_hermes_mcp(res, config_text)
    check_hermes_mcp_integration(res)
  else:
    res.add("MCP servers (Hermes)", "SKIP", f"no {CONFIG_FILE} — Hermes is not on this host")

  # ── Pi harness (a coding agent this fleet runs) ──
  # Pi's PRESENCE decides, never a version in a doc: no Pi on this host is not a fault. A
  # host WITH Pi whose fleet skills/extension are unwired has silently lost the adapter —
  # the deploy now RUNS install-pi-integration.sh, and this is the drift guard that says
  # whether it landed. `--check` is read-only: it reports the registration, it adds none.
  pi_dir = HOME / ".pi" / "agent"
  if (pi_dir / "bin" / "pi").exists() or pi_dir.is_dir():
    pi_check = FLEET_DEPLOY_HOME / "scripts" / "install-pi-integration.sh"
    if not pi_check.exists():
      res.add("Pi integration", "WARN",
              f"Pi is installed but {pi_check} was not deployed — the adapter cannot be wired",
              "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh")
    else:
      try:
        pi_proc = subprocess.run(["bash", str(pi_check), "--check"],
                                 capture_output=True, text=True, timeout=60)
      except (OSError, subprocess.TimeoutExpired) as _pi_err:
        res.add("Pi integration", "WARN", f"could not verify: {_pi_err}",
                "COULD NOT VERIFY — run install-pi-integration.sh --check by hand")
      else:
        _pi_txt = ((pi_proc.stdout or "") + (pi_proc.stderr or "")).strip()
        _pi_last = _pi_txt.splitlines()[-1] if _pi_txt else f"exit {pi_proc.returncode}"
        if pi_proc.returncode == 0:
          res.add("Pi integration", "PASS",
                  f"fleet skills + extension registered ({_pi_last})")
        else:
          res.add("Pi integration", "WARN", _pi_last,
                  "Run: bash ~/.steadfaste-fleet/scripts/install-pi-integration.sh   (then re-check)")

  # ── The declared fleet interpreter (FLEET_PYTHON) ──
  # ONE name for "the fleet python", provisioned per host by the deploy. Reported as a host fact:
  # the point of declaring it is that a WRONG one is visible in one place instead of seven (every
  # caller that used to re-derive a path). It is probed WITHOUT an inherited PYTHONPATH, because a
  # caller's environment must not decide whether the declared interpreter looks healthy.
  declared_py = fleet_env_get("PYTHON", "")
  _agent_env_file = HOME / ".steadfaste-fleet" / "agent.env"
  if not declared_py and _agent_env_file.is_file():
    for _line in _agent_env_file.read_text(errors="replace").splitlines():
      if _line.startswith("FLEET_PYTHON="):
        declared_py = _line.split("=", 1)[1].strip()
        break
  if not declared_py:
    res.add("Fleet python", "WARN", "no FLEET_PYTHON declared — the built-in order applies",
            "Run fleet-update.sh: it declares the fleet venv in ~/.steadfaste-fleet/agent.env")
  elif not Path(declared_py).expanduser().exists():
    res.add("Fleet python", "FAIL", f"FLEET_PYTHON points at nothing: {declared_py}",
            "Fix FLEET_PYTHON in ~/.steadfaste-fleet/agent.env, or run fleet-update.sh "
            "(it creates and fills an absent fleet venv)")
  else:
    try:
      _probe = subprocess.run(
        ["env", "-u", "PYTHONPATH", "-u", "PYTHONHOME", declared_py, "-c", "import yaml, mcp"],
        capture_output=True, timeout=60)
      _ok = _probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
      _ok = False
    res.add("Fleet python", "PASS" if _ok else "WARN",
            f"{declared_py} {'imports yaml + mcp' if _ok else 'cannot import yaml/mcp'}",
            "" if _ok else f"Repair: {FLEET_DEPLOY_HOME}/scripts/fix-fleet-venv.py")

  # ── Pre-commit hook ──
  expected_hook_path = hooks_dir / "pre-commit"
  expected_hooks_path = str(hooks_dir)

  if global_hooks_path.rstrip("/") == expected_hooks_path:
    res.add("Global hooksPath", "PASS", f"core.hooksPath → {expected_hooks_path}")
  elif global_hooks_path:
    res.add("Global hooksPath", "WARN",
        f"set to '{global_hooks_path}' (expected '{expected_hooks_path}')",
        f"Run: git config --global core.hooksPath {expected_hooks_path}")
  else:
    res.add("Global hooksPath", "FAIL", "not set",
        f"Run: git config --global core.hooksPath {expected_hooks_path}")

  if expected_hook_path.exists():
    content = expected_hook_path.read_text()
    has_enforcer_check = "governance-enforcer/__init__.py" in content
    if has_enforcer_check and "score-cycle" in content and "governance" in content:
      res.add("Pre-commit hook", "PASS", "installed governance + enforcer checks")
    elif "score-cycle" in content and "governance" in content:
      res.add("Pre-commit hook", "WARN",
          "missing enforcer plugin presence check",
          "Update: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
          " (current hook is missing enforcer verification)")
    else:
      res.add("Pre-commit hook", "WARN", "installed but may be outdated",
          "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh")
  else:
    res.add("Pre-commit hook", "FAIL", f"not found at {expected_hook_path}",
        "Install: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh\n"
        "The sanctioned deploy path installs and locks all hooks.")

  # ── Pre-push hook ──
  expected_push_hook = hooks_dir / "pre-push"
  if expected_push_hook.exists():
    push_content = expected_push_hook.read_text()
    if "pre-push-pull" in push_content:
      features = []
      features.append("lock-check")
      if "Changed-files syntax check" in push_content:
        features.append("syntax-check")
      res.add("Pre-push hook", "PASS", f"installed with {', '.join(features)}")
    else:
      res.add("Pre-push hook", "WARN", "installed but may be outdated")
  else:
    res.add("Pre-push hook", "WARN", "not installed",
        "Install: cp ~/steadfaste-fleet/ops/scripts/pre-push-pull ~/.steadfaste-fleet/hooks/pre-push\n"
        "Then: chmod +x ~/.steadfaste-fleet/hooks/pre-push")

  # ── Post-commit hook ──
  expected_post_commit = hooks_dir / "post-commit"
  expected_post_commit_src = FLEET_DEPLOY_HOME / "scripts" / "post-commit-audit"
  if not expected_post_commit.exists():
    res.add("Post-commit hook", "FAIL", "not installed",
        "Install: ln -sf ~/.steadfaste-fleet/scripts/post-commit-audit ~/.steadfaste-fleet/hooks/post-commit")
  elif expected_post_commit.is_symlink():
    target = expected_post_commit.resolve()
    if str(target) == str(expected_post_commit_src):
      if os.access(str(expected_post_commit), os.X_OK):
        res.add("Post-commit hook", "PASS",
            f"symlinked to post-commit-audit (executable)")
      else:
        res.add("Post-commit hook", "FAIL",
            "symlink target not executable",
            "Run: chmod +x ~/.steadfaste-fleet/scripts/post-commit-audit")
    else:
      res.add("Post-commit hook", "WARN",
          f"symlinks to {target} (expected {expected_post_commit_src})",
          f"Fix: ln -sf ~/.steadfaste-fleet/scripts/post-commit-audit ~/.steadfaste-fleet/hooks/post-commit")
  else:
    content = expected_post_commit.read_text()
    if "post-commit-audit" in content:
      res.add("Post-commit hook", "WARN",
          "is a file copy (expected symlink to post-commit-audit)")
    else:
      res.add("Post-commit hook", "WARN",
          "unknown content — expected post-commit-audit",
          "Install: ln -sf ~/.steadfaste-fleet/scripts/post-commit-audit ~/.steadfaste-fleet/hooks/post-commit")

  # ── Score-cycle CLI (old system) ──
  score_paths = [
    HOME / ".local" / "bin" / "score-cycle",
    Path("/usr/local/bin/score-cycle"),
    FLEET_DEPLOY_HOME / "scripts" / "score-cycle",
  ]
  found_score = None
  for p in score_paths:
    if p.exists():
      found_score = p
      break
  if found_score:
    # A CLI is only "old" when nothing invokes it. pre-commit-score resolves it from PATH and
    # HARD-BLOCKS without it; agent-governance-auditor.py runs it for auto-remediation — so
    # reporting it as a leftover invites removing a wired-in path (2026-10-14).
    consumers = _score_cycle_consumers()
    if consumers:
      res.add("Score-cycle", "PASS",
          f"score-cycle present at {found_score} — still invoked by "
          f"{', '.join(sorted(consumers))}")
    else:
      res.add("Score-cycle", "INFO",
          f"Old score-cycle found at {found_score} — no script invokes it; "
          "current governance uses MCP tools")
  else:
    res.add("Score-cycle", "OK",
        "Legacy score-cycle not present — MCP-based governance in use")

  # ── Stale governance locks ──
  # Uses heartbeat_at + ttl_seconds from the lock file.
  # A lock with a recent heartbeat (within TTL) is actively held — not stale.
  # Falls back to started_at > 24h for old locks without heartbeat_at.
  if not state_dir.exists():
    res.add("State directory", "INFO", "does not exist (will be created on first begin_change)")
  else:
    lock_files = list(state_dir.glob(".governance-*.json"))
    if lock_files:
      stale_count = 0
      active_count = 0
      now = time.time()
      for lf in lock_files:
        try:
          lock_data = json.loads(lf.read_text())
          # Primary check: heartbeat + TTL
          heartbeat_str = lock_data.get("heartbeat_at", "")
          ttl = lock_data.get("ttl_seconds", 3600)
          if heartbeat_str:
            try:
              hb_clean = heartbeat_str.replace("Z", "+00:00")
              hb_ts = datetime.fromisoformat(hb_clean).timestamp()
              elapsed = now - hb_ts
              if elapsed > ttl:
                stale_count += 1
                res.add(f"Stale lock ({lf.name})", "WARN",
                    f"heartbeat expired {elapsed:.0f}s ago (TTL: {ttl}s)",
                    f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")
              else:
                active_count += 1
            except (ValueError, TypeError):
              stale_count += 1
              res.add(f"Stale lock ({lf.name})", "WARN",
                  f"unparseable heartbeat: {heartbeat_str}",
                  f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")
          else:
            # Fallback: no heartbeat — use started_at > 24h heuristic
            started = lock_data.get("started_at", "")
            if started:
              try:
                started_ts = datetime.fromisoformat(started).timestamp()
                age_hours = (now - started_ts) / 3600
                if age_hours > 24:
                  stale_count += 1
                  res.add(f"Stale lock ({lf.name})", "WARN",
                      f"from {started} ({age_hours:.0f}h old, no heartbeat)",
                      f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")
                else:
                  active_count += 1
              except (ValueError, TypeError):
                stale_count += 1
                res.add(f"Stale lock ({lf.name})", "WARN",
                    f"unparseable timestamp: {started}",
                    f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")
            else:
              stale_count += 1
              res.add(f"Stale lock ({lf.name})", "WARN",
                  "no heartbeat or started_at field",
                  f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")
        except (json.JSONDecodeError, OSError):
          stale_count += 1
          res.add(f"Stale lock ({lf.name})", "WARN",
              "unparseable lock file",
              f"Remove: rm -f ~/.steadfaste-fleet/state/{lf.name}")

      if stale_count == 0:
        if active_count > 0:
          res.add("Governance locks", "PASS",
              f"{active_count} lock(s) active, 0 stale")
        else:
          res.add("Governance locks", "PASS",
              f"{len(lock_files)} lock(s), none stale")
    else:
      res.add("Governance locks", "PASS", "no lock files")

  # ── Permission checks on enforcement files ──
  _check_enforcer_permissions(res, plugin_dir, hooks_dir)

  # ── Immutability (chattr +i) checks ──
  _check_enforcer_immutability(res, plugin_dir, hooks_dir)

  # ── Plugin lock helper (hermes-plugin-lock) ──
  _check_plugin_lock_helper(res)

  # ── Root-owned blocked-IP generator copy (P1-A) ──
  _check_fix_blocked_ips_root_copy(res)

  # ── Governance bypass coverage ──
  enforcer_path = FLEET_REPO / "plugins" / "governance-enforcer" / "__init__.py"
  if enforcer_path.exists():
    enforcer_src = enforcer_path.read_text()
    # CR2 (2026-11-09): the classification TABLES live in the write-class
    # CONTRACT now (the enforcer delegates to it via loop-gov-classify.py), so
    # the bypass-closure markers split by ownership: tool-set + hook-behaviour
    # markers stay on the enforcer; the command-pattern markers are checked
    # against the CONTRACT they actually live in.
    contract_path = FLEET_REPO / "ops" / "services" / "fleet-governance" / "write_class.py"
    contract_src = contract_path.read_text() if contract_path.exists() else ""
    # NOTE: a "WRITE_TOOLS includes memory" marker lived here until 2026-11-17,
    # when `memory` was deliberately un-gated (operator decision, Luke): it writes
    # a local MEMORY.md OUTSIDE any git repo, so the lock was an impossible-by-design
    # demand per write, while mycortex — the fleet's actual memory STORE — is an MCP
    # tool this plugin never intercepts. The marker was RETIRED with that decision;
    # its absence is intentional and must NOT be "fixed" by restoring the gate.
    checks = [
      ("WRITE_TOOLS includes execute_code", '"execute_code"' in enforcer_src),
      ("WRITE_TOOLS includes text_to_speech", '"text_to_speech"' in enforcer_src),
      ("CONDITIONAL_WRITE_TOOLS includes process", '"process"' in enforcer_src),
      ("WRITE_PROCESS_ACTIONS defined", "WRITE_PROCESS_ACTIONS" in enforcer_src),
      ("fail-closed crash handler", "GOVERNANCE ENFORCER CRASHED" in enforcer_src),
      ("pipe not caught as write (no [>|>>])", "[>|>>]" not in enforcer_src),
      ("read-check before write-check", "read-only terminal fast-path" in enforcer_src.lower()),
      ("python3 -c pattern present", r"(python|python3)\s.*-c" in contract_src),
      ("bash -c pattern present", r"(bash|sh|zsh)\s+-c" in contract_src),
      ("script-exec pattern (python3 .py etc)", r"python3(?:\.\d+)?" in contract_src),
      ("script-exec pattern (node .js etc)", r"node|ruby|perl" in contract_src),
      # Substring checks, not regexes: the source stores the PATTERN text as
      # written, so match the single escaped `\s` the way the original did.
      ("grouped passwd alternation",
       r"(usermod|groupmod|useradd|groupadd|passwd)\s" in contract_src),
      ("no pip|npm in broad catch-all",
       "dpkg|brew" in contract_src and "pip|npm" not in contract_src.split("dpkg")[0]),
    ]
    all_pass = True
    for label, ok in checks:
      all_pass = all_pass and ok
    if all_pass:
      res.add("Governance coverage", "PASS", "all bypass closures validated")
    else:
      for label, ok in checks:
        if not ok:
          res.add(f"Governance gap ({label})", "FAIL",
              f"enforcer source is missing required guard",
              f"Update {enforcer_path} to include the missing guard")

    if state_dir.exists():
      # Lock NAMING and lock LIVENESS are two different questions — ask both.
      # The accepted-id list below must track every namespace that actually
      # mints session ids, and the remedy is gated on the lock's own heartbeat
      # because it is destructive.
      for verdict in classify_governance_locks(state_dir):
        res.add(verdict["name"], verdict["status"], verdict["detail"], verdict["fix"])
  else:
    res.add("Governance coverage", "INFO", "enforcer source not found in repo")

  # ── Git hooks verification ──
  # When core.hooksPath is set globally, git ignores .git/hooks/ entirely.
  # Any files or symlinks there are misleading dead weight — flag for removal.
  # Only the deployed hooks at FLEET_DEPLOY_HOME/hooks/ are active.
  hooks_via_global = bool(global_hooks_path.rstrip("/") == expected_hooks_path)
  repo_hooks_dir = FLEET_REPO / ".git" / "hooks"
  deployed_hooks_dir = FLEET_DEPLOY_HOME / "hooks"
  for hook_name in ("pre-commit", "pre-push", "post-commit", "post-merge", "post-push"):
    deployed_hook = deployed_hooks_dir / hook_name
    git_hook = repo_hooks_dir / hook_name
    repo_source = FLEET_REPO / ".steadfaste-fleet" / "hooks" / hook_name

    # Check 1: deployed hook exists
    if not deployed_hook.exists():
      res.add(f"Hook: {hook_name} (deployed)", "FAIL",
          f"missing at {deployed_hook}",
          "REQUIRED: Run: fleet-update.sh ")
      continue
    res.add(f"Hook: {hook_name} (deployed)", "PASS", f"present at {deployed_hook}")

    # Check 2: .git/hooks/ artifacts
    if hooks_via_global:
      # global hooksPath is set — .git/hooks/ is ignored by git entirely.
      # Any file or symlink there is misleading dead weight.
      if git_hook.is_symlink() or git_hook.exists():
        res.add(f"Hook: {hook_name} (.git)", "WARN",
            f"redundant artifact — ignored by git (core.hooksPath is active)",
            f"REQUIRED: rm -f {git_hook}")
    elif git_hook.is_symlink() and os.readlink(str(git_hook)) == str(deployed_hook):
      res.add(f"Hook: {hook_name} (.git)", "PASS", f"symlinked to deployed copy")
    elif git_hook.exists():
      res.add(f"Hook: {hook_name} (.git)", "WARN",
          "standalone copy — won't auto-update",
          f"REQUIRED: rm {git_hook} && ln -sf {deployed_hook} {git_hook}")
    else:
      res.add(f"Hook: {hook_name} (.git)", "FAIL",
          f"not installed: {git_hook}",
          f"REQUIRED: ln -sf {deployed_hook} {git_hook}")

    # Check 3: deployed hook is a valid symlink (post-merge is intentionally standalone)
    if hook_name == 'post-merge':
      pass  # intentionally standalone — registered via register() in fleet-update.sh
    elif deployed_hook.is_symlink():
      target = os.readlink(str(deployed_hook))
      target_path = Path(target) if target.startswith('/') else deployed_hook.parent / target
      if target_path.exists():
        res.add(f'Hook: {hook_name} (symlink)', 'PASS',
            chr(8594) + ' ' + target)
      else:
        res.add(f'Hook: {hook_name} (symlink)', 'FAIL',
            f'symlink target missing: {target}',
            'REQUIRED: Run: fleet-update.sh to re-deploy hooks')
    else:
      res.add(f'Hook: {hook_name} (symlink)', 'WARN',
          'not a symlink — may drift from updated source',
          'REQUIRED: rm and re-deploy via fleet-update.sh')

    # Check 4: deployed hook content matches repo source (SHA256)
    if repo_source.exists() and deployed_hook.exists():
      dep_hash = hashlib.sha256(deployed_hook.read_bytes()).hexdigest()
      src_hash = hashlib.sha256(repo_source.read_bytes()).hexdigest()
      if dep_hash == src_hash:
        res.add(f"Hook: {hook_name} (content)", "PASS", "matches repo source")
      else:
        res.add(f"Hook: {hook_name} (content)", "FAIL",
            "deployed hook differs from repo source",
            f"REQUIRED: Run: fleet-update.sh ")

  # ── Redundant local git hooks (repos with own hooks despite core.hooksPath) ──
  # When core.hooksPath is set globally, local .git/hooks/ are NEVER consulted
  # by git. Any hooks there are misleading: agents may think they're active
  # when they're not, or worse, they may become active if core.hooksPath is
  # ever removed. Scan for them and flag for removal.
  managed_hooks = {"pre-commit", "pre-push", "post-commit", "post-merge"}
  search_dirs = [
    FLEET_REPO.resolve(),
  ]
  # Also scan home-level .git dirs for other repos that might have hooks
  for d in HOME.iterdir():
    if not d.is_dir():
      continue
    git_dir = d / ".git"
    try:
      if git_dir.is_dir() and d not in search_dirs:
        search_dirs.append(d)
    except PermissionError:
      continue # can't access this directory — skip

  found_redundant = 0
  for repo_dir in sorted(set(search_dirs)):
    git_hooks = repo_dir / ".git" / "hooks"
    if not git_hooks.is_dir():
      continue
    for hook_file in git_hooks.iterdir():
      if hook_file.name in managed_hooks and hook_file.is_file() and not hook_file.name.endswith(".sample"):
        # This is a known managed hook in a local repo — redundant
        found_redundant += 1
        target = ""
        if hook_file.is_symlink():
          target = f" → {os.readlink(str(hook_file))}"
        res.add(f"Redundant hook ({repo_dir.name}/{hook_file.name})", "WARN",
            f"{hook_file}{target} — ignored by git when core.hooksPath is set",
            f"Remove: rm -f {hook_file}")

  if found_redundant == 0 and global_hooks_path.rstrip("/") == expected_hooks_path:
    res.add("Redundant local hooks", "PASS",
        "no redundant hooks found in local .git/hooks directories")

  # ── Bypass compliance check ──
  # If post-push hook left a bypass marker, refuse to pass until cleared.
  bypass_marker = state_dir / ".bypass-found"
  if bypass_marker.exists():
    bypass_details = bypass_marker.read_text().strip() if bypass_marker.stat().st_size > 0 else "unknown"
    res.add("Governance bypass", "FAIL",
        f"Bypass marker found: {bypass_marker}",
        f"Previous push had --no-verify commits. Fix and clear the marker:\n"
        f"  1. Re-do the commit through the pre-commit hook (no --no-verify)\n"
        f"  2. Push properly (no --no-verify on push either)\n"
        f"  3. rm -f {bypass_marker}")
  else:
    res.add("Governance bypass", "PASS", "no bypass markers found")

  # ── PENDING cycles ──
  # Unscored cycles indicate begin_change was called but feedback_accept
  # was never called. This is a governance leak.
  #
  # Distinguishes the CURRENT task's cycle from STALE prior-task cycles:
  # end_change unlinks the session lock file, so a PENDING cycle whose
  # task_id has NO active .governance-*.json lock is a LEAK — the agent
  # moved on without scoring it (observed 2026-08-05: 3 pinned-hooks-dogfood
  # cycles sat PENDING while later tasks ran). The current task's cycle
  # (active lock exists) is expected mid-session and reported as INFO.
  _loop_db = FLEET_DEPLOY_HOME / "data" / "loop-governance.db"
  _pending_count = 0
  if _loop_db.exists():
    try:
      import sqlite3
      # Active task_ids = those with a live lock file. The lock's EXISTENCE
      # is the active signal — end_change unlinks it on release. Filtering
      # on status == "executing" was wrong: begin_change with a plan writes
      # status "planning", so every planned task's PENDING cycle was
      # misclassified as a leak (observed 2026-08-08, orch-skill-lifecycle).
      # Only terminal-state locks (completed/cancelled) are treated as
      # inactive, matching the task state machine.
      _active_tasks = set()
      _state_dir = FLEET_DEPLOY_HOME / "state"
      _terminal_states = {"completed", "cancelled"}
      _lock_errors = 0
      if _state_dir.is_dir():
        for _lf in _state_dir.glob(".governance-*.json"):
          try:
            _ld = json.loads(_lf.read_text())
            if _ld.get("task_id") and _ld.get("status") not in _terminal_states:
              _active_tasks.add(_ld["task_id"])
          except (OSError, ValueError):
            _lock_errors += 1
      if _lock_errors:
        res.add("PENDING cycles", "WARN",
            f"{_lock_errors} governance lock file(s) unreadable — cannot verify active-task set",
            "Remove or repair the corrupt lock file(s) in " + str(_state_dir))
      _conn = sqlite3.connect(str(_loop_db))
      _conn.row_factory = sqlite3.Row
      # repo_slug (2026-12-14) says which repo's session opened the cycle. Older DBs
      # (and old tests) lack the column: select NULL so every row counts as unattributed.
      _has_slug = "repo_slug" in {c[1] for c in _conn.execute("PRAGMA table_info(loop_cycles)")}
      _pending = _conn.execute(
        "SELECT id, task_id, cycle_num, session_id, timestamp, "
        + ("repo_slug" if _has_slug else "NULL AS repo_slug")
        + " FROM loop_cycles WHERE decision='PENDING' LIMIT 5000"
      ).fetchall()
      _pending_count = len(_pending)
      if _pending_count:
        # Auto-resolve cycles older than 24 hours (abandoned sessions); timestamp is naive UTC
        _now = datetime.now(timezone.utc).replace(tzinfo=None)
        _fresh = []
        _stale_count = 0
        for r in _pending:
          try:
            _ts = datetime.fromisoformat(r['timestamp'].replace('Z', ''))
          except (ValueError, TypeError):
            _ts = _now - timedelta(days=7)
          if (_now - _ts).total_seconds() > 86400:
            _conn.execute(
              "UPDATE loop_cycles SET decision='MOVE_ON', outcome_note='auto-resolved by health check — >24h stale' WHERE id=?",
              (r['id'],)
            )
            _stale_count += 1
          else:
            _fresh.append(r)
        _conn.commit()
        if _stale_count:
          res.add(f"PENDING cycles", "INFO",
              f"auto-resolved {_stale_count} cycle(s) >24h old (abandoned sessions)")
        # Split: cycles with a live lock (current task — expected) vs
        # cycles whose task has no lock (moved on — leak).
        _current = [r for r in _fresh if r['task_id'] in _active_tasks]
        _leaked_all = [r for r in _fresh if r['task_id'] not in _active_tasks]
        # A push is blocked only by unscored cycles WITHIN THIS REPO (operator 2026-12-22):
        # another repo's leak is reported but must not stop this repo shipping. A row with
        # no repo_slug is unattributed, so it stays blocking (fail closed), and when the
        # current repo cannot be determined nothing is excused.
        _this_repo = _current_repo_slug()
        _leaked = [r for r in _leaked_all
                   if not _this_repo or not r['repo_slug'] or r['repo_slug'] == _this_repo]
        _other_repo = [r for r in _leaked_all if r not in _leaked]
        if _other_repo:
          _olines = [f"{r['task_id']}#{r['cycle_num']} [{r['repo_slug']}]" for r in _other_repo]
          res.add("PENDING cycles (other repos)", "WARN",
              f"{len(_other_repo)} unscored cycle(s) belong to other repo(s), not blocking {_this_repo}: "
              f"{', '.join(_olines[:5])}",
              "Their own sessions should score them via feedback_accept or feedback_override")
        if _leaked:
          def _fmt(r):
            sid = r['session_id'] or 'unknown'
            return f"{r['task_id']}#{r['cycle_num']} ({sid[:12]}...)"
          _lines = [_fmt(r) for r in _leaked]
          res.add(f"PENDING cycles", "FAIL",
              f"{len(_leaked)} unscored cycle(s) from finished task(s): {', '.join(_lines[:5])}",
              f"Score them via feedback_accept or cancel with feedback_override BEFORE starting new work")
        if _current:
          def _fmtc(r):
            sid = r['session_id'] or 'unknown'
            return f"{r['task_id']}#{r['cycle_num']}"
          _clines = [_fmtc(r) for r in _current]
          res.add("PENDING cycles", "INFO",
              f"{len(_current)} active-task cycle(s) (lock held): {', '.join(_clines[:3])} — score at end_change")
        if not _leaked and not _current:
          res.add("PENDING cycles", "PASS", "no unscored cycles")
      else:
        res.add("PENDING cycles", "PASS", "no unscored cycles")
      _conn.close()
    except Exception as _exc:
      res.add("PENDING cycles", "INFO", f"could not query: {_exc}")

  # ── Orphaned lock files ──
  # Lock files that exist but have no active MCP process.
  _lock_files = sorted(state_dir.glob(".governance-*.json"))
  if _lock_files:
    # Check if any are actually stale (no MCP server running)
    _mcp_running = bool(run_bg(["pgrep", "-f", "loop-gov-mcp"], timeout=5))
    if not _mcp_running:
      _names = ", ".join(f.name[:25] for f in _lock_files[:3])
      res.add("Orphaned locks", "FAIL",
          f"{len(_lock_files)} lock file(s) with no active MCP server: {_names}",
          f"Clean: rm -f {' '.join(str(f) for f in _lock_files)}")
    else:
      res.add("Orphaned locks", "PASS", f"{len(_lock_files)} lock(s), MCP server active")
  else:
    res.add("Orphaned locks", "PASS", "no lock files")

  # ── Skills gate presence ──
  # Verify the enforcer has the skills-loaded gate (structural enforcement)
  try:
    _enforcer_init = (plugin_src / "__init__.py").read_text()
    if "SKILLS_MARKER_DIR" in _enforcer_init:
      res.add("Skills gate", "PASS", "enforcer blocks writes without per-session skills markers")
    else:
      res.add("Skills gate", "WARN",
          "missing SKILLS_MARKER_DIR — skills gate not active",
          "Pull latest steadfaste-fleet and run fleet-update.sh")
  except (OSError, PermissionError) as e:
    res.add("Skills gate", "WARN",
        f"cannot read enforcer plugin to verify skills gate: {type(e).__name__}: {e}",
        "Fix permissions on " + str(plugin_src / "__init__.py") + " or run fleet-update.sh")


def check_hook_drift(res):
    """Check deployed hooks match repo source — prevents stale hooks from
    bypassing orchestrator-only path restrictions.

    Each deployed hook in ~/.steadfaste-fleet/hooks/ should be a symlink
    pointing to ~/.steadfaste-fleet/scripts/<name>. Compare the content of
    the resolved script against the repo source in ops/scripts/.
    """
    import hashlib as _hl

    HOOKS_DIR = FLEET_DEPLOY_HOME / "hooks"
    REPO_HOOKS = FLEET_REPO / "ops" / "scripts"
    if not HOOKS_DIR.is_dir():
        res.add("Hook content drift", "SKIP", "hooks directory not found")
        return

    # Hook → repo source mapping (pre-commit hook = pre-commit-score, etc.)
    HOOK_MAP = {
        "pre-commit": "pre-commit-score",
        "pre-push": "pre-push-pull",
        "post-commit": "post-commit-audit",
        "post-push": "post-push-audit",
        "prepare-commit-msg": "prepare-commit-msg-session",
        # post-merge is standalone — not checked here
    }
    # A missing hook here is a ROLLOUT gap, not a broken host: without it no commit is stamped
    # with a FLEET-Session trailer, so the close review stays whole-window (today's behaviour)
    # instead of scoping itself. WARN — a FAIL would block every push on a host whose only sin is
    # not having run the deploy yet (Rule 19).
    OPTIONAL_HOOKS = {"prepare-commit-msg"}

    # ── Multi-session repos (2026-10-19) ──
    # Two sessions in ONE repo cannot be told apart by git: the lock file is per session, but the
    # write gate is per repo, so a second session can ride the first one's lock and its commits get
    # stamped with that session's id — invisible and silently wrong. SURFACED here rather than
    # discovered later by reading git logs, which is exactly what it cost on 2026-10-19.
    try:
        import glob as _glob
        _state_dir = (Path(fleet_env_get("DEPLOY_HOME")
                           or (Path.home() / ".steadfaste-fleet"))) / "state"
        _by_repo: dict[str, list[str]] = {}
        for _lp in _glob.glob(str(_state_dir / ".governance-*.json")):
            try:
                with open(_lp, encoding="utf-8", errors="replace") as _fh:
                    _rec = json.load(_fh)
            except Exception:
                continue
            if isinstance(_rec, dict) and _rec.get("repo_path"):
                _by_repo.setdefault(str(_rec["repo_path"]), []).append(
                    str(_rec.get("session_id") or "?"))
        _shared = {r: s for r, s in _by_repo.items() if len(s) > 1}
        if _shared:
            for _repo, _sids in sorted(_shared.items()):
                res.add("Multi-session repo", "WARN",
                        f"{len(_sids)} live locks for {_repo}: {', '.join(sorted(_sids))}",
                        "Commits in this repo can be attributed to the wrong session; give each "
                        "session its own worktree, or serialise them")
        else:
            res.add("Multi-session repo", "PASS",
                    f"no repo has more than one live lock ({len(_by_repo)} repo(s) locked)")
    except Exception as _ms_err:
        res.add("Multi-session repo", "INFO", f"could not read locks: {_ms_err}")

    for hook_name, repo_name in sorted(HOOK_MAP.items()):
        hook_path = HOOKS_DIR / hook_name
        if not hook_path.exists():
            severity = "WARN" if hook_name in OPTIONAL_HOOKS else "FAIL"
            res.add(f"Hook drift: {hook_name}", severity,
                    f"hook not found at {hook_path}",
                    f"Run: fleet-update.sh to deploy hooks")
            continue

        # Deployed: resolve symlink → compare target file
        if hook_path.is_symlink():
            deployed_target = hook_path.resolve()
            while deployed_target.is_symlink():
                deployed_target = deployed_target.resolve()
        else:
            deployed_target = hook_path

        if not deployed_target.exists():
            res.add(f"Hook drift: {hook_name}", "FAIL",
                    f"symlink target {deployed_target} not found",
                    f"Run: fleet-update.sh to recreate hook")
            continue

        # Repo source
        repo_source = REPO_HOOKS / repo_name
        if not repo_source.exists():
            res.add(f"Hook drift: {hook_name}", "INFO",
                    f"repo source {repo_source} not found — skipping")
            continue

        # Compare content
        try:
            dep_md5 = _hl.md5(deployed_target.read_bytes()).hexdigest()
            src_md5 = _hl.md5(repo_source.read_bytes()).hexdigest()
        except OSError:
            res.add(f"Hook drift: {hook_name}", "WARN",
                    "could not read file for hash comparison")
            continue

        if dep_md5 == src_md5:
            res.add(f"Hook drift: {hook_name}", "PASS",
                    f"deployed matches repo ({dep_md5[:8]})")
        else:
            res.add(f"Hook drift: {hook_name}", "FAIL",
                    f"deployed {deployed_target.name} ({dep_md5[:8]}) != repo {repo_name} ({src_md5[:8]})",
                    f"Run: fleet-update.sh to redeploy hook")


def check_local_hooksPath_overrides(res):
  """7b. Scan all git repos for local core.hooksPath overrides that subvert the global setting.

  When core.hooksPath is set globally, git respects it for ALL repos.
  A local core.hooksPath (per-repo override) replaces the global setting
  for that repo only, effectively bypassing the global governance hooks.

  This check finds every git repo under $HOME and verifies its local
  core.hooksPath either matches the global or is unset.
  """
  global_hooks_path = run_bg(["git", "config", "--global", "core.hooksPath"], timeout=5)
  if not global_hooks_path:
    res.add("Local hooksPath override check", "SKIP",
        "Global core.hooksPath not set — cannot compare")
    return

  global_hooks = global_hooks_path.strip().rstrip("/")

  # Find all git repos under HOME
  try:
    raw = subprocess.run(
      ["find", str(HOME), "-maxdepth", "4", "-name", ".git", "-type", "d"],
      capture_output=True, text=True, timeout=15,
    ).stdout.strip()
  except (subprocess.TimeoutExpired, OSError):
    res.add("Local hooksPath override check", "INFO",
        "could not scan home directory for git repos")
    return

  if not raw:
    return

  EXCLUDED = {
    HOME / ".git",
    HOME / ".oh-my-zsh",
    HOME / ".hermes",
    HOME / ".brain",
    HOME / "__MACOSX",
    HOME / "Desktop",
    HOME / "Documents",
    HOME / "Downloads",
    HOME / "Music",
    HOME / "Pictures",
    HOME / "Videos",
    HOME / "Library",
    HOME / "Public",
    HOME / "Templates",
    HOME / "backups",
    HOME / "docker-data",
    HOME / "langfuse",
  }

  override_found = 0
  for path in raw.split("\n"):
    path = path.strip()
    if not path:
      continue
    repo_dir = Path(path).parent.resolve()
    skip = any(str(repo_dir).startswith(str(excl)) for excl in EXCLUDED)
    if skip:
      continue

    # Check local core.hooksPath
    local_hooks = run_bg(
      ["git", "-C", str(repo_dir), "config", "--local", "core.hooksPath"],
      timeout=5,
    ).strip()

    if not local_hooks:
      continue # no local override — inheriting global, good

    local_hooks = local_hooks.rstrip("/")
    if local_hooks == global_hooks:
      continue # local override matches global — benign

    # Pinned-repo exemption: pin_repos_with_own_hooks() points core.hooksPath
    # at a repo's OWN .git/hooks to preserve deploy-bare-repo hooks, and
    # fleet-update refreshes the cortex hook files there (2026-08-05).
    # If the hooks dir carries a cortex-managed hook, this is a legitimate
    # pin — freshness is verified by check_pinned_hooks_fresh (7c), so 7b
    # must NOT flag it. Only overrides pointing at dirs with NO cortex hooks
    # are genuine bypass vectors.
    local_hooks_dir = Path(local_hooks)
    _cortex_present = False
    _read_errors = []
    if local_hooks_dir.is_dir():
      for _hook_name in ("pre-commit", "pre-push"):
        _hook_path = local_hooks_dir / _hook_name
        if _hook_path.is_file():
          try:
            _head = _hook_path.read_bytes()[:2048].decode("utf-8", errors="replace")
          except OSError as e:
            _read_errors.append(f"{_hook_path}: {e}")
            continue
          if "Git " in _head and "hook" in _head:
            _cortex_present = True
            break
    if _read_errors:
      res.add(f"Local hooksPath override ({repo_dir.name})", "WARN",
          f"could not read {len(_read_errors)} hook file(s): " + "; ".join(_read_errors[:2]),
          "Fix permissions so hook provenance can be verified")
    if _cortex_present:
      continue # legitimately pinned — 7c verifies freshness

    # Mismatch found: local override differs from global and carries no
    # cortex hooks — genuine bypass vector.
    override_found += 1
    res.add(f"Local hooksPath override ({repo_dir.name})", "FAIL",
        f"core.hooksPath → '{local_hooks}' (global is '{global_hooks}')",
        f"Remove override: git -C {repo_dir} config --unset core.hooksPath "
        f"(or set it to '{global_hooks}' if intentional)")

  if override_found == 0:
    res.add("Local hooksPath override check", "PASS",
        "no per-repo overrides — all repos inherit global hooksPath")


def check_pinned_hooks_fresh(res):
    """7c. Pinned repos' hook FILES match deployed source.

    pin_repos_with_own_hooks() sets core.hooksPath to a repo's own
    .git/hooks to preserve its hooks — but never refreshed the hook FILES.
    Stale copies (Jul 24 gen vs deployed 42,585B pre-commit-score) lack the
    mandatory adversarial gate: commits get score-logging but NO adversarial
    verification (Titus audit 2026-08-05: 9 repos, grep -c adversarial = 0).
    For every repo with a local core.hooksPath, compare each cortex-managed
    hook file against the deployed source (_content_md5 strips the SOURCE
    header). Foreign hooks (no cortex banner) are skipped.
    """
    import hashlib as _hl
    import re as _re

    def _content_md5(path):
        """MD5 of file content with the cortex SOURCE header stripped."""
        try:
            if not path.is_file():
                return None
            text = path.read_bytes().decode("utf-8", errors="surrogateescape")
            lines = text.splitlines(keepends=True)
            # New layout: shebang + 2-line SOURCE header + blank
            if len(lines) >= 4 and lines[0].startswith("#!") and lines[1].startswith("# SOURCE:") and "Do NOT edit" in lines[2]:
                return _hl.md5(("".join([lines[0]] + lines[4:])).encode("utf-8", errors="surrogateescape")).hexdigest()
            # Legacy layout: header at top, shebang inside content
            if len(lines) >= 3 and lines[0].startswith("# SOURCE:") and "Do NOT edit" in lines[1]:
                return _hl.md5(("".join(lines[3:])).encode("utf-8", errors="surrogateescape")).hexdigest()
            # No header — raw content
            return _hl.md5(path.read_bytes()).hexdigest()
        except (OSError, PermissionError):
            return None

    global_hooks = run_bg(["git", "config", "--global", "core.hooksPath"], timeout=5).strip().rstrip("/")
    if not global_hooks:
        return  # global hooksPath unset — the 7b check covers that

    # Crawl for repos (same bases/exclusions as fleet-update pin crawl)
    try:
        raw = subprocess.run(
            ["find", "/home", "/opt", "/srv", "/var/www", "/var/repo", "/Users",
             "-maxdepth", "8",
             "-name", ".git", "-type", "d",
             "-not", "-path", "*/Library/*",
             "-not", "-path", "*/node_modules/*"],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        res.add("Pinned hooks fresh", "INFO", "could not scan for git repos")
        return

    HOOK_MAP = {
        "pre-commit": "pre-commit-score",
        "pre-push": "pre-push-pull",
        "post-commit": "post-commit-audit",
        "post-push": "post-push-audit",
        "prepare-commit-msg": "prepare-commit-msg-session",
    }

    stale = []
    checked = 0
    for path in raw.split("\n"):
        path = path.strip()
        if not path:
            continue
        git_dir = Path(path)
        local_hooks = run_bg(
            ["git", "--git-dir", str(git_dir), "config", "--local", "core.hooksPath"],
            timeout=5,
        ).strip().rstrip("/")
        if not local_hooks or local_hooks == global_hooks:
            continue  # not pinned (or matches global) — shared hooks handle it
        # Pinned repo: its hooks dir is the local hooksPath
        hooks_dir = Path(local_hooks)
        if not hooks_dir.is_dir():
            stale.append(f"{git_dir.parent.name}: hooksPath {hooks_dir} missing")
            continue
        for hook_name, repo_name in HOOK_MAP.items():
            hook_file = hooks_dir / hook_name
            if not hook_file.exists():
                continue  # no such hook — nothing to compare
            # Skip foreign hooks (no cortex banner). The cortex banner
            # "#  <name> — Git <type> hook" sits after a ~200-byte box-drawing
            # line (─ = 3 UTF-8 bytes each) — scan 2KB to be safe.
            try:
                head = hook_file.read_bytes()[:2048].decode("utf-8", errors="replace")
            except OSError as e:
                stale.append(f"{git_dir.parent.name}: cannot read {hook_file}: {e}")
                continue
            if "Git " not in head or "hook" not in head:
                continue  # foreign hook — preserved by design
            deployed_src = FLEET_DEPLOY_HOME / "scripts" / repo_name
            if not deployed_src.exists():
                continue
            file_md5 = _content_md5(hook_file)
            src_md5 = _content_md5(deployed_src)
            checked += 1
            if file_md5 != src_md5:
                stale.append(f"{git_dir.parent.name}/{hook_name} "
                             f"({file_md5[:8] if file_md5 else '?'} != "
                             f"{src_md5[:8] if src_md5 else '?'})")

    if stale:
        res.add("Pinned hooks fresh", "FAIL",
            f"{len(stale)} stale pinned hook(s): " + "; ".join(stale[:6]),
            "Run: bash ops/scripts/fleet-update.sh --force-all (refreshes pinned "
            "hook files from deployed source; foreign hooks preserved)")
    elif checked == 0:
        res.add("Pinned hooks fresh", "PASS",
            "no pinned repos with cortex hooks to compare")
    else:
        res.add("Pinned hooks fresh", "PASS",
            f"all {checked} pinned hook file(s) match deployed source")


def check_install(res):
  """8. Install footprint: core files and directories present."""
  missing = []
  for rel_path, kind, desc in CORE_FOOTPRINT:
    p = HOME / rel_path
    if kind == "d" and not p.is_dir():
      missing.append((desc, rel_path))
    elif kind == "f" and not p.is_file():
      missing.append((desc, rel_path))

  if not missing:
    res.add("Install footprint", "PASS", "all core paths present")
  else:
    for desc, rel_path in missing[:5]:
      res.add(f"Install ({desc})", "FAIL", f"missing: {rel_path}",
          f"Run: bash {INSTALL_SCRIPT}")
    if len(missing) > 5:
      res.add(f"Install ({len(missing)} missing)", "FAIL", "run install.sh to fix")

  if SYMLINK_AUDIT.exists():
    out = run_bg(["bash", str(SYMLINK_AUDIT)], timeout=15)
    if "BROKEN" in out or "MISMATCH" in out:
      res.add("Symlinks", "WARN", "some symlinks need attention",
          "Run: bash ~/steadfaste-fleet/ops/scripts/manage/symlink-audit.sh")
    elif "ALL OK" in out or "OK" in out:
      res.add("Symlinks", "PASS", "all symlinks valid")
    else:
      res.add("Symlinks", "INFO", "symlink audit ran (check output manually)")


def check_stale_deploys(res):
  """Check ~/.steadfaste-fleet/scripts/ for orphaned or mis-deployed files."""
  cortex_update = Path.home() / "steadfaste-fleet" / "ops" / "scripts" / "fleet-update.sh"
  if not cortex_update.exists():
    return

  content = cortex_update.read_text()
  deploy_home = Path.home() / ".steadfaste-fleet"
  destinations = set()

  for line in content.splitlines():
    line = line.strip()
    if not (line.startswith("register ") or line.startswith("register_orch ")) or line.startswith("#"):
      continue
    m = re.match(r'register(?:_orch)?\s+"([^"]+)"\s+"([^"]+)"', line)
    if not m:
      continue
    src = m.group(1)
    dest_str = m.group(2)
    dest_str = dest_str.replace("${FLEET_DEPLOY_HOME}", str(deploy_home))
    dest_str = dest_str.replace("${HOME}", str(Path.home()))
    dest = Path(dest_str)

    # On non-orch hosts, skip register_orch entries (they don't deploy here)
    if line.startswith("register_orch ") and AGENT_ROLE != "orchestrator":
      continue

    destinations.add(dest)

    repo_src = Path.home() / "steadfaste-fleet" / src
    if not repo_src.exists():
      res.add("Deploy source missing", "FAIL",
          f"{src} → {dest_str}",
          f"Remove register line for {src} in fleet-update.sh")

    if dest.is_symlink():
      # Resolve the symlink target — if it's a known register() destination,
      # this is an intentional cortex-managed symlink (e.g. hook → script).
      # The symlink "prevents drift" — when the source updates, the hook
      # automatically follows without a redeploy. Skip the warning.
      resolved = dest.resolve()
      if resolved in destinations:
        res.add(f"Deploy symlink: {dest.name}", "INFO",
            f"intentional — resolved to registered path {resolved.relative_to(deploy_home)}")
      else:
        res.add(f"Deploy symlink: {dest.name}", "WARN",
            "Should be a copy, not a symlink",
            f"Run: cp --remove-destination $(readlink {dest}) {dest}")
    elif dest.exists():
      if not dest.is_file():
        res.add(f"Deploy not regular: {dest.name}", "WARN",
            "Not a regular file",
            f"Remove and re-deploy: rm {dest} && fleet-update.sh ")

  scripts_dir = deploy_home / "scripts"
  if scripts_dir.exists():
    # Local-only no_agent cron scripts — NOT in repo, created per-host.
    # They are intentionally absent from register() mappings; must not be
    # flagged as stale. Mirrors the preserve list in fleet-update.sh
    # clean_stale_deploys(). (2026-08-02: adding the doctor cron-runtime
    # check surfaced these as "stale" — they were already preserved by the
    # deployer, the doctor just didn't know about them.)
    preserve = {
      "agent-daily-bible-reading.py",
      "local-clickhouse-log-cleanup.sh",
    }
    for f in sorted(scripts_dir.rglob("*")):
      if f.is_file() and f.suffix in (".py", ".sh") and "__pycache__" not in str(f):
        if f in destinations or f.name in preserve:
          continue
        # Systematic local-* rule — mirrors fleet-update.sh
        # clean_stale_deploys(): ANY local- prefixed script is
        # deployed-only (created per-host, not in repo). The hand-maintained
        # preserve list above can't anticipate every new local-* script, so
        # the prefix match is the durable rule — the list is belt-and-braces.
        # (2026-08-21: doctor falsely flagged local-prod-db-backup.sh on
        # joseph's host as stale; the deployer would have preserved it.)
        if f.name.startswith("local-"):
          continue
        size = f.stat().st_size
        res.add(f"Stale deploy: {f.relative_to(deploy_home)}", "WARN",
            f"{size:,} bytes — not in any register() mapping",
            # Never prescribe a bare `rm`: this file may be a deployment we made
            # and later renamed, OR something that exists only on this host.
            # Those look identical from here, and the 2026-08-03
            # local-cwr-file-processing loss came from guessing wrong. Files WE
            # deployed are reclaimed automatically (quarantined, restorable) by
            # the deploy's ownership inventory; anything else is the operator's
            # call, and moving it aside keeps it recoverable.
            f"Decide by hand, then move it aside — NOT rm: "
            f"mv {f} {deploy_home}/state/deploy-quarantine/ "
            f"(restorable; see ops/scripts/manage/reclaim-orphaned-deploys.py)")


def check_install_sh_refs(res):
  """Verify install.sh's repo path references resolve.

  install.sh uses helper functions (_scripts, _offline, _core_gov, _deploy,
  _dashboard) to reference repo files. When ops/scripts/ was restructured into
  subdirectories (install/, health/, manage/) in Aug 2026, these refs went
  stale and every fresh install silently fell back to outdated inline
  heredocs (e.g. a 7KB heartbeat.py instead of the 20KB repo version, and
  stub bootstrap-brain.sh / check-memory-budget.sh). This check catches that
  class of regression so the installer can't rot unnoticed.
  """
  if not INSTALL_SCRIPT.exists():
    return
  src = INSTALL_SCRIPT.read_text(errors="replace")
  helpers = {
    "_scripts": FLEET_REPO / "ops" / "scripts",
    "_offline": FLEET_REPO / "ops" / "offline",
    "_core_gov": FLEET_REPO / "core" / "governance",
    "_deploy": FLEET_REPO / "ops" / "install" / "deploy",
    "_dashboard": FLEET_REPO / "ops" / "services" / "dashboard",
  }
  stale = []
  for helper, base in helpers.items():
    for m in re.finditer(r"\$\(%s\)/([\w./-]+)" % re.escape(helper), src):
      rel = m.group(1)
      if not (base / rel).exists():
        line_no = src[: m.start()].count("\n") + 1
        line = src.splitlines()[line_no - 1].strip()
        if line.startswith("#"):
          continue
        stale.append(f"{helper}/{rel} (line {line_no})")
  if stale:
    try:
      rel_install = str(INSTALL_SCRIPT.relative_to(FLEET_REPO))
    except ValueError:
      rel_install = str(INSTALL_SCRIPT)
    res.add("Install refs", "WARN",
        f"{len(stale)} stale path reference(s) in install.sh — fresh installs "
        "fall back to inline heredocs",
        "Fix paths in " + rel_install + ": "
        + "; ".join(stale[:8]))
  else:
    res.add("Install refs", "PASS",
        "install.sh repo path references all resolve")


def check_stale_skills(res):
  """Check deployed skills for orphans (no repo source) and missing (not deployed).

  Scans ~/.hermes/skills/<cat>/<name>/ vs ~/steadfaste-fleet/skills/<cat>/<name>/
  and vs Hermes Agent default & optional skills.

  Orphans are flagged as WARN. Missing skills (repo has them, deployed doesn't)
  are flagged as INFO with remediation hint.
  """
  repo_skills = FLEET_REPO / "skills"
  deployed_skills = HERMES_HOME / "skills"
  hermes_agent_dir = HERMES_HOME / "hermes-agent"

  if not repo_skills.is_dir() or not deployed_skills.is_dir():
    return

  def _index_skills(root: Path) -> dict:
    """Build {(cat, name): path} from root/<cat>/<name>/SKILL.md.
    Also builds set of skill names (without category) for fuzzy matching."""
    result = {}
    if not root.is_dir():
      return result
    for cat_dir in root.iterdir():
      if not cat_dir.is_dir() or cat_dir.name.startswith("."):
        continue
      for skill_dir in cat_dir.iterdir():
        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
          result[(cat_dir.name, skill_dir.name)] = skill_md
    return result

  # ── Build indexes ──
  deployed = _index_skills(deployed_skills)
  repo_sk = _index_skills(repo_skills)

  # Hermes defaults: both skills/ and optional-skills/
  hermes_sk = {}
  for subdir in ("skills", "optional-skills"):
    hermes_sk.update(_index_skills(hermes_agent_dir / subdir))

  # Build set of Hermes default skill names (without category) for loose matching
  hermes_names = {name for (_cat, name) in hermes_sk}

  # ── 1. Orphaned deployed skills ──
  orphans = []
  for (cat, name) in sorted(deployed.keys()):
    # local-* skills are host-managed promotion candidates: created per-host
    # (not in repo), collected for fleet evaluation by agent-collect-skills.sh.
    # Mirror the cron rule ("local-* crons silently excluded" — checks.py
    # orphan cron scan) — the doctor must NOT flag them as orphans.
    if name.startswith("local-"):
      continue
    in_repo = (cat, name) in repo_sk
    in_hermes = (cat, name) in hermes_sk or name in hermes_names
    if not in_repo and not in_hermes:
      # Double-check: Hermes built-in skills have metadata.hermes in SKILL.md
      # even when not found in hermes_agent_dir (e.g. on macOS where the
      # path may differ). Skip these — they're not orphans.
      try:
        skill_md = deployed[(cat, name)]
        fm_text = skill_md.read_text().split('---', 2)
        if len(fm_text) >= 2 and 'metadata:\n  hermes:' in fm_text[1]:
          continue  # Hermes built-in skill — not an orphan
      except (OSError, ValueError, KeyError) as e:
        orphans.append(f"{cat}/{name} (unreadable: {type(e).__name__})")
        continue
      orphans.append(f"{cat}/{name}")

  if orphans:
    res.add(f"Stale skills: orphaned", "WARN",
        f"{len(orphans)} deployed skill(s) have no repo or Hermes source: {', '.join(orphans[:12])}",
        f"Remove: rm -rf ~/.hermes/skills/<cat>/<name> for each orphan, or add to repo/skills/")
  else:
    res.add("Stale skills: orphans", "PASS", "all deployed skills have a repo or Hermes source")

  # ── 2. Missing deployed skills ──
  missing = []
  for (cat, name) in sorted(repo_sk.keys()):
    if (cat, name) not in deployed:
      missing.append(f"{cat}/{name}")

  if missing:
    res.add(f"Stale skills: missing", "INFO",
        f"{len(missing)} repo skill(s) not deployed: {', '.join(missing[:12])}",
        f"Run: fleet-update.sh")
  else:
    res.add("Stale skills: missing", "PASS", "all repo skills are deployed")

  # ── 3. Ambiguous skill names (same name in multiple categories) ──
  def _find_ambiguous(indexes, label):
    """Detect when the same skill name appears in multiple categories."""
    name_cats = {}
    for (cat, name) in indexes:
      name_cats.setdefault(name, []).append(cat)
    ambiguous = {name: cats for name, cats in name_cats.items() if len(cats) > 1}
    if ambiguous:
      details = "; ".join(f"{name} → {', '.join(cats)}" for name, cats in sorted(ambiguous.items()))
      res.add(f"Stale skills: ambiguous names ({label})", "WARN",
          f"Skill name(s) exist in multiple categories: {details}",
          f"Consolidate into one category: rm -rf ~/.hermes/skills/<keep-cat>/<name> (delete duplicate).")
    else:
      res.add(f"Stale skills: ambiguous names ({label})", "PASS", "no duplicate skill names")

  _find_ambiguous(deployed.keys(), "deployed")
  _find_ambiguous(repo_sk.keys(), "repo")


def check_deploy_checksums(res):
  """Check MD5 checksums of deployed files vs repo source across ALL mappings.

  Covers three categories:
  1. register() entries in fleet-update.sh (scripts → ~/.steadfaste-fleet/scripts/)
  2. Non-register path mappings (plugins, AGENTS.md, SOUL.md, profiles)
  3. Governance plugin symlink vs copy detection
  """
  import hashlib as _hl

  repo_dir = FLEET_REPO
  deploy_home = FLEET_DEPLOY_HOME
  if not repo_dir.is_dir():
    return

  def _md5(path):
    """Compute MD5 hex digest of a file. Returns None on error."""
    try:
      if path.is_file():
        return _hl.md5(path.read_bytes()).hexdigest()
    except (OSError, PermissionError):
      return None
    return None

  def _content_md5(path):
    """Compute MD5 hex digest of file content with SOURCE header stripped.

    fleet-update.sh adds a 2-line SOURCE header + blank to deployed .sh/.py
    files. Since 2026-08-02 the header sits BELOW the shebang (so direct
    ./script.py execution still works); legacy deployed files have the
    header at the top. Layouts stripped:
      #!/usr/bin/env python3      ← shebang (kept)
      # SOURCE: <path>            ← dropped
      # Do NOT edit this file — edit the source above and run: bash fleet-update.sh
      (blank)                     ← dropped
    or legacy:
      # SOURCE: <path>            ← dropped
      # Do NOT edit this file — edit the source above and run: bash fleet-update.sh
      (blank)                     ← dropped

    This function strips the header before computing the hash, so checksums
    match the repo source. Returns None on error.
    """
    try:
      if not path.is_file():
        return None
      raw = path.read_bytes()
      text = raw.decode("utf-8", errors="surrogateescape")
      lines = text.splitlines(keepends=True)
      # New layout: shebang line 0, header lines 1-3 → keep shebang, drop header
      if len(lines) >= 4 and lines[0].startswith("#!") and lines[1].startswith("# SOURCE:") and "Do NOT edit" in lines[2]:
        content = "".join([lines[0]] + lines[4:])
      # Legacy layout: header lines 0-2, content (incl. shebang) from line 3
      elif len(lines) >= 3 and lines[0].startswith("# SOURCE:") and "Do NOT edit" in lines[1]:
        # Strip the 3-line header
        content = "".join(lines[3:])
      else:
        content = text
      return _hl.md5(content.encode("utf-8", errors="surrogateescape")).hexdigest()
    except (OSError, PermissionError):
      return None

  def _check_pair(label, src_path, dest_path, res):
    """Check a single source→dest pair and report if MD5 differs.

    Uses _content_md5() for the deployed (dest) path to account for the
    3-line SOURCE header that fleet-update.sh prepends. Reports both
    the raw and stripped comparison for transparency.
    """
    src_md5 = _md5(src_path)
    dst_md5 = _md5(dest_path)
    dst_content_md5 = _content_md5(dest_path)

    if src_md5 is None and dst_md5 is None:
      return # neither exists — skip
    if src_md5 is None:
      res.add(f"Checksum: {label}", "WARN",
          f"source missing: {src_path.relative_to(repo_dir) if src_path.is_relative_to(repo_dir) else src_path}",
          f"File referenced but not found in repo — update register() entry")
      return
    if dst_md5 is None:
      res.add(f"Checksum: {label}", "WARN",
          f"deployed copy missing: {dest_path}",
          f"Run: fleet-update.sh ")
      return
    if src_md5 == dst_md5:
      res.add(f"Checksum: {label}", "PASS", "content matches repo source")
    elif dst_content_md5 is not None and src_md5 == dst_content_md5:
      res.add(f"Checksum: {label}", "PASS",
          f"content matches (after stripping SOURCE header)")
    else:
      res.add(f"Checksum: {label}", "FAIL",
          f"MD5 mismatch — deployed copy differs from repo source"
          f"{' (even after stripping SOURCE header)' if dst_content_md5 is not None else ''}",
          f"REQUIRED: Run: fleet-update.sh to resync")

  # ── Category 1: Parse register() entries from fleet-update.sh ──
  # NOTE (2026-08-05): MEMORY.md/USER.md are intentionally NOT registered —
  # they are Hermes-owned user memory (~/.hermes/memories/). Deploying them
  # made every fleet-update overwrite personalized memory with the seed
  # template, and this sweep then FAILed on the healthy personalized state
  # ("Run fleet-update.sh to resync" = the destructive action). Never
  # re-add memory files to the register map.
  cortex_update = repo_dir / "ops" / "scripts" / "fleet-update.sh"
  if cortex_update.exists():
    content = cortex_update.read_text()
    for line in content.splitlines():
      line = line.strip()
      if not line.startswith("register ") or line.startswith("#"):
        continue
      m = re.match(r'register\s+"([^"]+)"\s+"([^"]+)"', line)
      if not m:
        continue
      src_rel = m.group(1)
      dest_str = m.group(2)
      dest_str = dest_str.replace("${FLEET_DEPLOY_HOME}", str(deploy_home))
      dest_str = dest_str.replace("${HOME}", str(HOME))
      src_path = repo_dir / src_rel
      dest_path = Path(dest_str)
      if not dest_path.exists() and not src_path.exists():
        continue # both missing — skip silent (handled by check_stale_deploys)
      label = src_rel.split("/")[-1] # use filename as label
      _check_pair(label, src_path, dest_path, res)

  # ── Category 2: Non-register path mappings ──
  # NOTE (2026-11-04): AGENTS.md is NOT mapped here. It is PER-REPO — seeded
  # from docs/templates/AGENTS.seed.md via seed-project.sh; there is no global
  # ~/.hermes/AGENTS.md to checksum (the sync was removed in the per-repo
  # change). Mapping it here caused a false "Checksum: AGENTS.md" FAIL on any
  # host whose stale ~/.hermes copy differed or was missing. Per-repo AGENTS
  # presence is covered by check_dev_repo_agents.
  known_mappings = [
    # (label, repo_source_path, deployed_path)
    ("Governance plugin __init__.py", repo_dir / "plugins" / "governance-enforcer" / "__init__.py",
     HERMES_HOME / "plugins" / "governance-enforcer" / "__init__.py"),
    ("Governance plugin plugin.yaml", repo_dir / "plugins" / "governance-enforcer" / "plugin.yaml",
     HERMES_HOME / "plugins" / "governance-enforcer" / "plugin.yaml"),
    ("Governance plugin README.md", repo_dir / "plugins" / "governance-enforcer" / "README.md",
     HERMES_HOME / "plugins" / "governance-enforcer" / "README.md"),
  ]

  # SOUL.md is NOT added here — it is Hermes-owned identity (~/.hermes/SOUL.md),
  # managed by Hermes, not fleet-synced (removed 2026-11-04 with check_soul_sync /
  # soul-merge). The fleet governs agents via per-repo AGENTS.md only.

  for label, src, dst in known_mappings:
    _check_pair(label, src, dst, res)


def check_script_naming(res):
    """Check that cron script names match their cron names and follow prefix conventions."""
    if not JOBS_FILE.exists():
        return
    try:
        data = json.loads(JOBS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = job.get("name", "")
        script = job.get("script", "")
        if not name or not script:
            continue

        # Naming conventions apply only to no_agent jobs, where the script IS
        # the job. LLM-driven jobs (no_agent=False) may attach a shared
        # context-injection script (e.g. session-active-guard.py reused by
        # several *-workday crons) whose stdout is injected into the prompt —
        # its name is unrelated to the cron name by design.
        if not job.get("no_agent", False):
            continue

        script_stem = Path(script).stem  # e.g. 'agent-foo' from 'manage/agent-foo.sh'

        # lib/ modules are shared libraries, not cron scripts — the naming
        # and prefix conventions apply to scripts only. The
        # agent-bus-retry-sweep cron deliberately runs lib/bus_outbox.py
        # directly (documented pattern; joseph PROPOSAL 2026-08-28).
        if Path(script).parent.name == "lib":
            continue

        # Check 1: script name and cron name should share a base. Allow:
        # - script starts with cron name (agent-foo → agent-foo.py) ✅
        # - cron name starts with script name (agent-foo-weekday → agent-foo.py) ✅ (shared script)
        # Normalize: replace _ with - for comparison (agent-session_cache = agent-session-cache)
        script_norm = script_stem.replace("_", "-")
        name_norm = name.replace("_", "-")
        if not script_norm.startswith(name_norm) and not name_norm.startswith(script_norm):
            res.add(f"Script naming: {name}", "WARN",
                f"script '{script}' does not match cron name '{name}'",
                "Rename the script to match the cron name, or vice versa")

        # Check 2: script has correct prefix matching cron
        if name.startswith("agent-") and not script_stem.startswith("agent-"):
            res.add(f"Script prefix: {name}", "WARN",
                f"script '{script}' lacks 'agent-' prefix",
                f"Rename script to match cron name: {name}.sh (or .py)")
        elif name.startswith("orch-") and not script_stem.startswith("orch-"):
            res.add(f"Script prefix: {name}", "WARN",
                f"script '{script}' lacks 'orch-' prefix",
                f"Rename script to match cron name: {name}.sh (or .py)")
        elif name.startswith("local-") and not script_stem.startswith("local-"):
            res.add(f"Script prefix: {name}", "WARN",
                f"script '{script}' lacks 'local-' prefix",
                f"Rename script to match cron name: {name}.sh (or .py)")


# ── Skill loadability ─────────────────────────────────────────────────────────
# Pi's own validators, from dist/core/skills.js: MAX_NAME_LENGTH 64,
# MAX_DESCRIPTION_LENGTH 1024, name must match ^[a-z0-9-]+$ with no leading,
# trailing or doubled hyphen. Every cross-client harness applies the same rules
# (it is the Agent Skills spec), so the repo pass and the published pass must
# apply ONE copy of the rule — a second, looser implementation is how binding
# stops binding.
_SKILL_NAME_RE = re.compile(r"[a-z0-9-]+")


def _loader_skill_files(root):
    """The SKILL.md files a coding agent's loader actually reaches under `root`.

    Mirrors Pi's traversal (dist/core/skills.js): a directory holding SKILL.md IS
    one skill and recursion STOPS there; dot-dirs and node_modules are skipped;
    symlinked directories are followed. ONE traversal serves both the repo and the
    published pass, so a difference between the two counts is evidence about the
    tree rather than about two implementations.
    """
    seen = []

    def walk(d):
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            try:
                if e.name == "SKILL.md" and e.is_file():
                    seen.append(Path(e.path))
                    return
            except OSError:
                return
        for e in entries:
            if e.name.startswith(".") or e.name == "node_modules":
                continue
            try:
                if e.is_dir():
                    walk(e.path)
            except OSError:
                continue

    walk(root)
    return seen


_TEXT_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+):")

# Only the frontmatter matters for the loader rules; the body after `---` is
# irrelevant. A bounded prefix keeps check_skills_loadable ~O(frontmatter)
# instead of O(whole SKILL.md). description is capped at 1024, name at 64, so
# any conforming frontmatter fits far inside this.
_SKILL_READ_BUDGET = 8192


def _text_frontmatter_defects(text):
    """The loader's rules a plain text scan can apply WITHOUT risking a false alarm.

    A file that does not start with `---`, an unterminated frontmatter, a
    duplicated TOP-LEVEL key, and a missing top-level `description`. Name charset,
    YAML parse errors and length limits are NOT covered — the caller reports that
    they were skipped rather than implying they passed.
    """
    if not text.startswith("---"):
        return ["no frontmatter (file does not start with ---)"]
    end = text.find("\n---", 3)
    if end < 0:
        return ["unterminated frontmatter"]
    keys, dupes, has_desc = set(), [], False
    for line in text[3:end].splitlines():
        m = _TEXT_KEY_RE.match(line)          # column 0 only = top-level key
        if not m:
            continue
        if m.group(1) == "description":
            has_desc = True
        if m.group(1) in keys:
            dupes.append(m.group(1))
        keys.add(m.group(1))
    out = []
    if dupes:
        out.append("duplicate mapping key(s): " + ", ".join(sorted(set(dupes))))
    if not has_desc:
        out.append("description is required")
    return out


def _skill_defects(path, yaml_mod):
    """Reasons a loader would REFUSE this SKILL.md; [] when the file is fine.

    `yaml_mod` is the yaml module, or None when the doctor's interpreter cannot
    import it. The doctor runs under whatever `python3` is on PATH, and that
    interpreter often lacks PyYAML (measured on esther 2026-10-22) — a gate that
    only works on a host which happens to have a library is not a gate, so the
    check degrades to the text scan above and REPORTS the degradation instead of
    staying silent about it. A checker that reports a PASS over files it never
    read is the worst outcome of the three.

    Perf: only the FRONTMATTER is needed for the loader rules (name, description,
    charset); the body after the closing `---` is irrelevant. A bounded prefix is
    read rather than the whole (often multi-KB) SKILL.md — measured 2026-11-16:
    whole-file reads made this check ~4.7s over ~250 skills. description is
    capped at 1024 chars and name at 64, so a conforming frontmatter is always
    well under _SKILL_READ_BUDGET; a frontmatter that somehow exceeds it is
    reported as unterminated, which is correct for a file that large.

    Verdicts are pinned in both directions by
    tests/test_skills_loadable_check.py: test_large_body_does_not_break_the_
    frontmatter_verdict (bounded read accepts a >2x-budget body) and
    test_duplicate_key_still_detected_with_the_c_loader (the CSafeLoader node
    walk still reports a duplicated key).
    """
    try:
        with open(path, "rb") as f:
            text = f.read(_SKILL_READ_BUDGET).decode("utf-8", errors="replace")
    except OSError as e:
        return [f"unreadable ({type(e).__name__})"]
    if yaml_mod is None:
        return _text_frontmatter_defects(text)
    if not text.startswith("---"):
        return ["no frontmatter (file does not start with ---)"]
    end = text.find("\n---", 3)
    if end < 0:
        return ["unterminated frontmatter"]
    try:
        # Prefer the C-accelerated loader: it is ~9x faster on the frontmatter
        # sweep (measured 2026-11-16: 383 skills ×2 parses 2.84s → 0.31s) and
        # yields the SAME node tree, so the dup-detection walk below is
        # unchanged. Compose ONCE and reuse that node for dup detection instead
        # of calling compose a second time, and let a compose failure surface
        # as the same "does not parse" verdict as a safe_load failure.
        _Loader = getattr(yaml_mod, "CSafeLoader", None) or yaml_mod.SafeLoader
        node = yaml_mod.compose(text[3:end], Loader=_Loader)
        fm = yaml_mod.load(text[3:end], Loader=_Loader)
    except yaml_mod.YAMLError as e:
        return [f"frontmatter does not parse: {str(e).splitlines()[0]}"]
    if not isinstance(fm, dict):
        return [f"frontmatter is {type(fm).__name__}, not a mapping"]

    # PyYAML silently keeps the LAST of two identical keys; the loader REJECTS the
    # file. Walk the node tree so the check sees what the loader sees.
    dupes = []

    def walk_nodes(node):
        if isinstance(node, yaml_mod.MappingNode):
            seen = set()
            for k, v in node.value:
                key = str(getattr(k, "value", k))
                if key in seen:
                    dupes.append(key)
                seen.add(key)
                walk_nodes(v)
        elif isinstance(node, yaml_mod.SequenceNode):
            for i in node.value:
                walk_nodes(i)

    walk_nodes(node)

    out = []
    if dupes:
        out.append("duplicate mapping key(s): " + ", ".join(sorted(set(dupes))))
    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        out.append("description is required")
    elif len(desc) > 1024:
        out.append(f"description exceeds 1024 characters ({len(desc)})")
    name = str(fm.get("name") or "")
    if not name:
        out.append("name is required")
    elif not _SKILL_NAME_RE.fullmatch(name):
        out.append(f"name {name!r} has invalid characters (lowercase a-z, 0-9, hyphens only)")
    elif len(name) > 64:
        out.append(f"name exceeds 64 characters ({len(name)})")
    elif "--" in name or name.startswith("-") or name.endswith("-"):
        out.append(f"name {name!r} must not start or end with, or double, a hyphen")
    return out


def check_skills_loadable(res):
    """Would an Agent-Skills loader silently DROP one of our skills?

    Every harness reads the same cross-client tree and applies the same spec: the
    frontmatter must parse as YAML, `description` is REQUIRED and non-empty, and
    `name` must be lowercase a-z/0-9/hyphens. A file failing any of those is
    dropped from the agent's skill index without an error anyone reads.

    Measured 2026-10-22: 30 deprecated redirect stubs carried no description, so
    the "merged into X, load that instead" body they exist to deliver reached NO
    coding agent on ANY host — the stub was invisible dead weight, and nothing in
    the repo noticed. This check is what notices.

    Repo-owned defects FAIL (we own the source and can fix them). Defects in the
    published tree that the repo does not own WARN: a per-item rule belongs only
    to the items the checker owns, and a plugin dump is fixed at its plugin, not
    here.
    """
    skills_dir = FLEET_REPO / "skills"
    try:
        import yaml as yaml_mod
    except ImportError:
        yaml_mod = None
    repo_rel = set()
    bad = []
    if skills_dir.is_dir():
        for p in _loader_skill_files(skills_dir):
            rel = p.parent.relative_to(skills_dir)
            repo_rel.add(str(rel))
            defects = _skill_defects(p, yaml_mod)
            if defects:
                bad.append((str(rel), defects))
    if yaml_mod is None:
        res.add("Skills loadable", "WARN",
            f"checked {len(repo_rel)} repo skill(s) in TEXT mode — the doctor's "
            f"interpreter ({sys.executable}) cannot import yaml, so the name-charset, "
            f"YAML-parse and length rules were NOT applied",
            "Run the doctor with an interpreter that can import the declared set: "
            "~/.steadfaste-fleet/venv/bin/python3 "
            "~/.steadfaste-fleet/scripts/fleet-doctor.py — or repair the fleet venv with "
            "python3 ops/scripts/manage/fix-fleet-venv.py")
    for rel, defects in bad[:10]:
        res.add("Skills loadable", "FAIL", f"{rel} — " + "; ".join(defects),
            "Fix the frontmatter so every Agent-Skills loader accepts the file. "
            "`description` is REQUIRED; `name` must be lowercase a-z/0-9/hyphens. "
            "Quote any description containing ': ' — unquoted it is invalid YAML.")
    if len(bad) > 10:
        res.add(f"Skills loadable ({len(bad)} total)", "FAIL",
            f"{len(bad) - 10} more repo SKILL.md files a loader would refuse",
            "Re-run this check after fixing: python3 ops/scripts/manage/fleet-doctor.py")
    if not bad and repo_rel and yaml_mod is not None:
        res.add("Skills loadable", "PASS",
            f"all {len(repo_rel)} repo skills pass the Agent-Skills loader rules")

    published = Path.home() / ".agents" / "skills"
    if not published.is_dir():
        return
    foreign = []
    for p in _loader_skill_files(published):
        try:
            rel = str(p.parent.relative_to(published))
        except ValueError:
            continue
        if rel in repo_rel:
            continue
        defects = _skill_defects(p, yaml_mod)
        if defects:
            foreign.append((rel, defects))
    if foreign:
        shown = "; ".join(rel for rel, _ in foreign[:3])
        res.add("Skills loadable (published)", "WARN",
            f"{len(foreign)} skill(s) in ~/.agents/skills that this repo does not own "
            f"would be dropped by a loader: {shown}",
            "Not repo-owned (a Hermes default, or a plugin install such as "
            "openclaw). Fix it at its owner — patching the published copy here is "
            "overwritten by the next deploy or plugin install.")


def check_skills_version(res):
    """Check that all repo skills have a version field in frontmatter."""
    SKILLS_DIR = FLEET_REPO / "skills"
    if not SKILLS_DIR.is_dir():
        return
    no_version = []
    unreadable = []
    for skill_md in sorted(SKILLS_DIR.rglob("SKILL.md")):
        try:
            content = skill_md.read_text()
        except (OSError, UnicodeDecodeError) as e:
            unreadable.append(f"{skill_md.relative_to(FLEET_REPO)} ({type(e).__name__})")
            continue
        if not re.search(r'^version:\s+\S', content, re.MULTILINE):
            name = "unknown"
            m = re.search(r'^name:\s+(.+)$', content, re.MULTILINE)
            if m:
                name = m.group(1).strip()
            rel_path = skill_md.relative_to(FLEET_REPO)
            no_version.append((name, str(rel_path)))
    if unreadable:
        res.add("Skill version", "WARN",
            f"{len(unreadable)} skill file(s) unreadable: " + "; ".join(unreadable[:5]),
            "Fix permissions so the version check covers every skill")
    if no_version:
        for name, path in no_version[:10]:
            res.add(f"Skill version: {name}", "WARN",
                f"no version field — {path}",
                "Add 'version: 1.0.0' to SKILL.md frontmatter")
        if len(no_version) > 10:
            res.add(f"Skills version ({len(no_version)} total)", "WARN",
                f"{len(no_version) - 10} more skills missing version field",
                "Add version to all SKILL.md files")


def check_skill_fences(res):
    """Detect repo SKILL.md files with unbalanced markdown code fences.

    The agent-fixer has stripped trailing ``` fences from skills five times
    (change-test-loop: 14568284, 2214153d, f41f8f76, 297ffa9d + 2026-08-01
    working-tree corruption), and 134 skills were imported as truncated
    skill_view dumps (9a9efa91) with odd fence counts. An odd fence count
    corrupts rendering for every agent that loads the skill.
    """
    SKILLS_DIR = FLEET_REPO / "skills"
    if not SKILLS_DIR.is_dir():
        return
    unbalanced = []
    unreadable = []
    for skill_md in sorted(SKILLS_DIR.rglob("SKILL.md")):
        try:
            content = skill_md.read_text()
        except (OSError, UnicodeDecodeError) as e:
            unreadable.append(f"{skill_md.relative_to(FLEET_REPO)} ({type(e).__name__})")
            continue
        n = sum(1 for line in content.splitlines() if line.lstrip().startswith("```"))
        if n % 2 != 0:
            rel = skill_md.relative_to(FLEET_REPO)
            unbalanced.append((n, str(rel)))
    if unreadable:
        res.add("Skill fences", "WARN",
            f"{len(unreadable)} skill file(s) unreadable: " + "; ".join(unreadable[:5]),
            "Fix permissions so the fence check covers every skill")
    if unbalanced:
        for n, path in unbalanced[:10]:
            res.add("Skill fences", "WARN", f"{path} — {n} fences (unbalanced)",
                "Restore the missing/stray fence (git checkout -- <file>)")
        if len(unbalanced) > 10:
            res.add(f"Skill fences ({len(unbalanced)} total)", "WARN",
                f"{len(unbalanced) - 10} more files unbalanced",
                "Most are 9a9efa91 truncated imports — re-collect from Joseph")


def check_skill_stubs(res):
    """Detect repo SKILL.md files that are truncated stubs.

    The Jul-17 imports (9a9efa91, 2347d26a, 70160929) landed 131 skills as
    ~1KB stubs because the old collect-agent-skills.sh truncated bus messages
    at 1000 chars. Stub files carry the literal 'Full content (truncated)'
    marker and cut off mid-content. Any agent that loads a stubbed skill gets
    a broken playbook — this is a FAIL, not a WARN.

    Recovery: the full content survives in agent-local
    state/skill-contents/idx_N.txt caches (always full — only delivery was
    cut). Run the fleet recovery: deploy agent-skill-stub-audit.py, EXEC it
    with --send on each source agent, then restore the returned content into
    skills/ and re-run fleet-update.
    """
    SKILLS_DIR = FLEET_REPO / "skills"
    if not SKILLS_DIR.is_dir():
        return
    stubs = []
    unreadable = []
    for skill_md in sorted(SKILLS_DIR.rglob("SKILL.md")):
        try:
            content = skill_md.read_text()
        except (OSError, UnicodeDecodeError) as e:
            unreadable.append(f"{skill_md.relative_to(FLEET_REPO)} ({type(e).__name__})")
            continue
        # Stubs are ~1KB. The size guard applies to BOTH markers — a full
        # doc that merely quotes 'Full content (truncated)' (e.g. the
        # steadfaste-fleet skill doc) is not a stub.
        if len(content) < 1500 and (
            "Full content (truncated)" in content
            or "--- End skill ---" in content
        ):
            rel = skill_md.relative_to(FLEET_REPO)
            stubs.append((skill_md.stat().st_size, str(rel)))
    if unreadable:
        res.add("Skill stubs", "WARN",
            f"{len(unreadable)} skill file(s) unreadable: " + "; ".join(unreadable[:5]),
            "Fix permissions so the stub check covers every skill")
    if stubs:
        for size, path in stubs[:10]:
            res.add("Skill stubs", "FAIL",
                f"{path} — {size} bytes, truncated (Full content (truncated))",
                "Replace with full copy from agent state/skill-contents cache: "
                "EXEC agent-skill-stub-audit.py --send on each source agent, then "
                "copy the returned full content over skills/ and run fleet-update.sh")
        if len(stubs) > 10:
            res.add(f"Skill stubs ({len(stubs)} total)", "FAIL",
                f"{len(stubs) - 10} more truncated skills",
                "Most are 9a9efa91 truncated imports — replace with full copies from agent caches")


# Per-phase remedy for the doctor-probe results (the msg text comes from
# task-db.py; the remedy is doctor-domain, kept here only).
_TASK_PROBE_REMEDY = {
    "connectivity": ("Check mycortex Postgres is running: "
                     "sg docker -c 'docker ps | grep mycortex-postgres'"),
    "add": "Schema may be missing/read-only — run fleet-update.sh, check tasks.schema_version",
    "readback": "Check tasks.tasks RLS policies and tasks.task_list()",
    "cleanup": "Check tasks.task_archive_old / task transitions (fleet-update.sh)",
}


def _task_db_verdicts_from_probe(out):
    """Map the task-db.py `doctor-probe` JSON to check verdict rows.

    Mirrors check_task_db's original per-phase verdicts (byte-for-byte on the
    healthy PASS rows; the FAIL rows carry the same prefix + remedy) so the
    collapse from 6 subprocesses to 1 cannot drift what the doctor reports.
    `out` is the raw stdout of `task-db.py doctor-probe --repo <name>` ("" when
    the process produced nothing). Returns a list of res.add() arg tuples.
    """
    if not out:
        return [("Task DB connectivity", "FAIL",
                 "task-db.py pending returned no output",
                 _TASK_PROBE_REMEDY["connectivity"])]
    try:
        data = json.loads(out)
    except (json.JSONDecodeError, TypeError):
        return [("Task DB connectivity", "FAIL",
                 f"task-db.py output not valid JSON: {out[:200]}",
                 "Check mycortex Postgres: sg docker -c 'docker exec "
                 "mycortex-postgres psql -U mycortex -d mycortex -c \"SELECT 1\"'")]
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return [("Task DB connectivity", "FAIL",
                 f"task-db.py doctor-probe malformed: {out[:200]}",
                 "Check task-db.py deployment (fleet-update.sh)")]
    rows = []
    for r in data["results"]:
        name = ("Task DB connectivity" if r.get("check") == "connectivity"
                else "Task DB write-probe")
        if r.get("status") == "PASS":
            rows.append((name, "PASS", r.get("msg", "")))
        else:
            remedy = _TASK_PROBE_REMEDY.get(r.get("part")) or _TASK_PROBE_REMEDY["readback"]
            rows.append((name, r.get("status", "FAIL"), r.get("msg", ""), remedy))
    return rows


def check_task_db(res):
    """Check that task-db.py exists, reaches Postgres, AND can write.

    Write-probe (design task-workflow.md §8 L2): seed a source='doctor-probe'
    row through the LIVE task-db.py write path, read it back, then complete +
    archive it. Catches the F-04 class — a CLI that prints valid JSON while
    writes silently no-op (the old todo-db.py rc=0 bug).

    Latency: this check used to run SIX `python3 task-db.py` subprocesses
    (pending, add, list, update x2, save-end) sequentially — ~7.0s of
    interpreter startup. task-db.py now has a `doctor-probe` subcommand that
    runs the same write paths IN ONE process and prints a single JSON object;
    this check calls it once. Behavior/verdicts are unchanged (the probe still
    exercises task_upsert + the v005 transitions + task_archive_old).
    """
    task_script = FLEET_DEPLOY_HOME / "scripts" / "task-db.py"
    if not task_script.is_file():
        res.add("Task DB script", "FAIL",
            f"Not found at {task_script}",
            "Run: fleet-update.sh to deploy task-db.py")
        return

    # One in-process roundtrip instead of six subprocesses. The repo is named
    # EXPLICITLY: task queries are repo-scoped (cycle 12593) and this probe runs
    # from a cron/agent cwd that need not be a git repo.
    out = run_bg(["python3", str(task_script), "doctor-probe",
                  "--repo", FLEET_REPO.name], timeout=60)
    for verdict in _task_db_verdicts_from_probe(out):
        res.add(*verdict)


def check_task_lifecycle_v2(res):
    """TL-v2 S7 checks: schema_version>=5, task_events RLS, telegram notify
    health, stale inbox rows, .env perms.

    Design: docs/design/task-lifecycle-v2.md §12 (S7 slice). These FAIL/WARN
    loudly so a host silently degraded to v1 semantics is never mistaken for
    a healthy v2 deployment.
    """
    task_script = FLEET_DEPLOY_HOME / "scripts" / "task-db.py"
    if not task_script.is_file():
        return  # check_task_db already FAILs on the missing script

    # Load the CLI once as a module: every probe below goes through its psql
    # seam (read-only), never through a subprocess that could mutate.
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("task_db_v2check", task_script)
    if spec is None or spec.loader is None:
        res.add("Task Lifecycle v2 schema", "FAIL",
                "cannot load task-db.py module for probe",
                "Check task-db.py deployment (fleet-update.sh)")
        return
    tdb = _ilu.module_from_spec(spec)
    spec.loader.exec_module(tdb)

    # ── 1. schema_version >= 5 (READ-ONLY probe; FAIL when older) ──
    # A health check REPORTS; it does not apply DDL. Until 2026-10-28 this ran
    # `task-db.py --apply-schema`, and cmd_apply_schema resolved migrate.py from
    # a candidate list that preferred the REPO WORKING TREE — so an unattended
    # tick applied an UNCOMMITTED migration to the live database ~50 s after the
    # file was written, bypassing the register map (backlog 72b2c69b). The
    # version now comes from a plain SELECT on the same read seam.
    ver = 0
    try:
        ver_out = tdb.psql(
            "SELECT COALESCE(MAX(version), 0) FROM tasks.schema_version;")
        ver = int((ver_out or "").strip().splitlines()[0] or 0)
    except (SystemExit, ValueError, IndexError):
        ver = 0
    if ver < 5:
        res.add("Task Lifecycle v2 schema", "FAIL",
                f"tasks schema_version = {ver} (< 5) — paused/switch/"
                "story-slice/by-correlation and task_events unavailable",
                "Run: bash fleet-update.sh (deploys + migrates to v007)")
    else:
        res.add("Task Lifecycle v2 schema", "PASS",
                f"tasks schema_version = {ver} (v2 lifecycle available)")

    # ── 1b. the DEPLOYED migrations may be AHEAD of the live DB ────
    # Report the divergence and name the deploy path that is allowed to close
    # it. Applying the difference here is exactly the defect above.
    # Guarded: checks.py and task-db.py are deployed together, but the doctor
    # must not crash on a host mid-deploy whose deployed task-db.py predates the
    # helper. An unreadable deployed level is reported, never guessed.
    dep_ver = None
    _dep_probe = getattr(tdb, "deployed_schema_version", None)
    if callable(_dep_probe):
        _dep = _dep_probe()
        dep_ver = _dep if isinstance(_dep, int) else None
    if dep_ver is not None and dep_ver > ver:
        res.add("Task Lifecycle v2 schema sources", "WARN",
                f"live tasks.schema_version {ver} < deployed schema dir "
                f"{dep_ver} — this host is behind its deployed migrations",
                "Run: bash fleet-update.sh (applies the DEPLOYED schema as "
                "DB owner)")

    # ── 2. task_events RLS assertion (FAIL when forgeable) ────────
    # Security R-1: app roles must have SELECT only (INSERT via the
    # SECURITY DEFINER task_log_event); no direct UPDATE/DELETE grants.
    tdb = _ilu.module_from_spec(spec)
    spec.loader.exec_module(tdb)
    try:
        rls_out = tdb.psql(
            "SELECT relrowsecurity FROM pg_class "
            "WHERE oid = 'tasks.task_events'::regclass;")
        rls_on = rls_out.strip() == "t"
        grants_out = tdb.psql(
            "SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
            "FROM information_schema.role_table_grants "
            "WHERE table_schema='tasks' AND table_name='task_events' "
            "AND grantee LIKE 'mycortex_reader%';")
        grants = set(g for g in (grants_out or "").split(",") if g)
        forged = bool(grants & {"UPDATE", "DELETE"})
        if rls_on and not forged:
            res.add("Task Lifecycle v2 events RLS", "PASS",
                    f"RLS={rls_on}, reader grants: {', '.join(sorted(grants)) or 'SELECT-only'}")
        elif not rls_on:
            res.add("Task Lifecycle v2 events RLS", "FAIL",
                    "RLS not enabled on tasks.task_events",
                    "Run: bash fleet-update.sh (applies v005 event RLS)")
        else:
            res.add("Task Lifecycle v2 events RLS", "FAIL",
                    f"reader has forgeable grants: {', '.join(sorted(grants))}",
                    "Revoke UPDATE/DELETE on tasks.task_events from "
                    "mycortex_reader (security R-1)")
    except SystemExit:
        res.add("Task Lifecycle v2 events RLS", "FAIL",
                "probe query failed (schema v<5 or table missing)",
                "Run: bash fleet-update.sh")

    # ── 3. Telegram notify health (WARN when failures persist) ───
    try:
        from lib.telegram_notify import telegram_notify_health
    except ImportError:
        res.add("Task Lifecycle v2 telegram notify", "WARN",
                "lib.telegram_notify not importable (deploy issue?)",
                "Run: bash fleet-update.sh")
        return
    try:
        health = telegram_notify_health()
        if health.get("failures", 0) > 0 or health.get("last_error"):
            res.add("Task Lifecycle v2 telegram notify", "WARN",
                    f"{health['failures']} failure(s); last: "
                    f"{(health.get('last_error') or '')[:120]} "
                    f"(sent={health['sent']}, coalesced={health['coalesced']})",
                    "Check ~/.steadfaste-fleet/state/telegram-notify.log and "
                    "TELEGRAM_BOT_TOKEN / TELEGRAM_HOME_CHANNEL in ~/.hermes/.env")
        else:
            res.add("Task Lifecycle v2 telegram notify", "PASS",
                    f"sent={health['sent']}, failures=0, "
                    f"env_perms_ok={health.get('env_perms_ok')}")
    except Exception as e:
        res.add("Task Lifecycle v2 telegram notify", "WARN",
                f"health probe failed: {type(e).__name__}: {e}",
                "Check the telegram_notify state file")

    # ── 4. Stale inbox tasks (WARN — sweep should have returned them) ──
    try:
        stale = tdb.psql(
            "SELECT count(*) FROM tasks.tasks WHERE source = 'inbox' "
            "AND status = 'in_progress' "
            "AND status_changed_at < now() - make_interval(hours => 1);")
        if stale.strip() and int(stale) > 0:
            res.add("Task Lifecycle v2 stale inbox", "WARN",
                    f"{stale.strip()} inbox task(s) stuck in_progress > 1h "
                    "(stale sweep should have returned them to pending)",
                    "Check agent-message-handler cron ran task_stale_sweep; "
                    "or return manually: task-db.py update <id> --status pending")
        else:
            res.add("Task Lifecycle v2 stale inbox", "PASS",
                    "no stale inbox tasks (sweep healthy)")
    except SystemExit:
        res.add("Task Lifecycle v2 stale inbox", "WARN",
                "probe failed — schema v<5?",
                "Run: bash fleet-update.sh")

    # ── 5. .env permissions 600 (WARN — telegram token exposure) ──
    env_file = Path.home() / ".hermes" / ".env"
    if env_file.is_file():
        mode = env_file.stat().st_mode & 0o777
        if mode != 0o600:
            res.add("Task Lifecycle v2 .env perms", "WARN",
                    f"{env_file} mode is {oct(mode)[2:]} (want 600) — "
                    "telegram token readable by others",
                    f"chmod 600 {env_file}")
        else:
            res.add("Task Lifecycle v2 .env perms", "PASS",
                    ".env mode 600 (token protected)")


def check_skill_drift(res):
    """Check for drift between repo source and deployed skills.

    Scans every skill in ~/.hermes/skills/ that has a matching path
    in ~/steadfaste-fleet/skills/. Reports which direction the drift is:

      PASS — deployed == repo source (in sync)
      WARN — repo source has changed, deploy pending (normal after edit)
      WARN — deployed copy is newer, repo source stale (agent forgot to commit)

    Skills without a repo counterpart (Hermes defaults) are skipped.
    """
    deploy_skills = HOME / ".hermes" / "skills"
    repo_skills = FLEET_REPO / "skills"
    if not deploy_skills.is_dir() or not repo_skills.is_dir():
        return

    drifted = []  # (skill_name, direction, repo_md5, deployed_md5, mtime_detail)
    in_sync = 0
    skipped = 0

    for skill_md in sorted(deploy_skills.rglob("SKILL.md")):
        rel = skill_md.relative_to(deploy_skills)
        repo_md = repo_skills / rel

        if not repo_md.is_file():
            skipped += 1  # Hermes default — not ours
            continue

        try:
            dep_md5 = hashlib.md5(skill_md.read_bytes()).hexdigest()
            src_md5 = hashlib.md5(repo_md.read_bytes()).hexdigest()
        except (OSError, PermissionError):
            skipped += 1
            continue

        if dep_md5 == src_md5:
            in_sync += 1
            continue

        # Drift detected — determine direction via mtime (coarse) and git status
        skill_name = skill_md.parent.name
        cat_dir = skill_md.parent.parent.name
        label = f"{cat_dir}/{skill_name}"

        repo_mtime = repo_md.stat().st_mtime
        dep_mtime = skill_md.stat().st_mtime

        if dep_mtime > repo_mtime + 60:  # 1-minute tolerance for filesystem jitter
            direction = "deployed-newer"
            hint = f"Deployed copy is newer than repo source ({skill_md}). Commit the repo source before fleet-update overwrites it."
        elif repo_mtime > dep_mtime + 60:
            direction = "repo-newer"
            hint = f"Repo source has changed but deployed copy is stale ({repo_md}). Run fleet-update.sh."
        else:
            # Mtimes are within tolerance — treat as equal-content different
            direction = "content-mismatch"
            hint = f"Content differs but timestamps similar ({skill_md}). Likely needs fleet-update.sh."

        drifted.append((label, direction, hint))

    for label, direction, hint in drifted:
        if direction == "deployed-newer":
            res.add(f"Skill drift: {label}", "WARN", hint,
                "Recover it with: python3 ops/scripts/manage/reconcile-stranded-skills.py "
                "(report first; --apply copies pure supersets only) — then commit it as its "
                "OWN governed change, so the cycle's diff matches its task id.")
        else:
            res.add(f"Skill drift: {label}", "WARN", hint,
                "Run: fleet-update.sh")

    if not drifted and in_sync > 0:
        res.add("Skill drift", "PASS", f"{in_sync} skills in sync, {skipped} Hermes defaults skipped")
    elif in_sync > 0:
        res.add("Skill drift", "WARN",
            f"{len(drifted)} drifted, {in_sync} in sync, {skipped} Hermes defaults skipped",
            "Resolve each drift entry above — recovery is its OWN governed change "
            "(see reconcile-stranded-skills.py), not part of the update cycle. If you are NOT "
            "fixing it now, record the decision, or the check is reported as UNDISPOSED: "
            "fleet-doctor.py --disposition \"Skill drift\" --as deferred --owner <you> "
            "--reason \"<why>\"")


def check_mem_plugins(res):
  """Memory/guard plugins: mycortex-mem + prompt-guard deployed copies match repo source.

  The plugin SOURCES live in the repo (plugins/mycortex-mem, plugins/prompt-guard);
  fleet-update.sh deploys copies to ~/.hermes/plugins/. This check verifies the
  deployed copy is byte-identical to the repo source (deploy sync parity) and that
  the plugins are enabled in config.yaml. Deploy != load: content changes activate
  only after the gateway process is re-started by an operator.
  """
  config_text = read_file(CONFIG_FILE)
  for plugin in ("mycortex-mem", "prompt-guard"):
    plugin_dir = HERMES_HOME / "plugins" / plugin
    plugin_src = FLEET_REPO / "plugins" / plugin
    if plugin_dir.exists() and (plugin_dir / "__init__.py").exists():
      res.add(f"{plugin} plugin", "PASS", f"installed at ~/.hermes/plugins/{plugin}")
      deployed_init = plugin_dir / "__init__.py"
      repo_init = plugin_src / "__init__.py"
      if deployed_init.exists() and repo_init.exists():
        deployed_hash = hashlib.sha256(deployed_init.read_bytes()).hexdigest()
        repo_hash = hashlib.sha256(repo_init.read_bytes()).hexdigest()
        if deployed_hash == repo_hash:
          res.add(f"{plugin} content", "PASS", "copy matches repo source")
        else:
          res.add(f"{plugin} content", "FAIL",
              "deployed copy differs from repo — stale after git update",
              "REQUIRED: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
              " (sanctioned deploy path — copies from repo plugins/ dir)")
      else:
        res.add(f"{plugin} content", "WARN",
            "can't compare — source or deployed __init__.py missing")
      enabled = plugin in config_text and "enabled" in config_text
      if enabled:
        res.add(f"{plugin} config", "PASS", "enabled in config.yaml")
      else:
        res.add(f"{plugin} config", "WARN",
            "not enabled in config.yaml",
            "Add to plugins.enabled or run: hermes plugins enable " + plugin)
    else:
      res.add(f"{plugin} plugin", "WARN", "not installed",
          "Run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh (deploys from repo)")


def check_mycortex_parity(res):
    """Mycortex parity gate — RETIRED 2026-08-03, notice removed 2026-09-29.

    The parity gate was the legacy → mycortex MIGRATION gate (prove the two
    engines retrieve equivalently BEFORE the flip). The flip happened; the
    legacy brain is deprecated and removed. The golden set is retained as a
    regression fixture only. The retirement notice has been broadcast long
    enough — emitting it every run forever is noise; the check is now a no-op.
    """
    return


def check_nginx_dir_purity(res):
    """Fail if any NON-nginx conf lives in ops/install/deploy/nginx/.

    The dir must contain ONLY nginx configs. nginx-badbots.conf is a
    FAIL2BAN filter (not nginx); it moved to
    ops/install/deploy/fail2ban/filter.d/ on 2026-08-05 after it broke an
    nginx -t test harness that globbed nginx/*.conf. Fail2ban filters are
    identifiable by their [Definition]/failregex markers — any conf in the
    nginx dir carrying them is misplaced and must be moved.
    """
    nginx_dir = FLEET_REPO / "ops" / "install" / "deploy" / "nginx"
    if not nginx_dir.is_dir():
        res.add("Nginx dir purity", "INFO", "nginx deploy dir missing — nothing to scan")
        return
    misplaced = []
    unreadable = []
    for conf in sorted(nginx_dir.glob("*.conf")):
        try:
            text = conf.read_text(errors="ignore")
        except (OSError, PermissionError) as e:
            unreadable.append(f"{conf.name} ({type(e).__name__})")
            continue
        if "[Definition]" in text or "failregex" in text:
            misplaced.append(conf.name)
    if unreadable:
        res.add("Nginx dir purity", "WARN",
            f"{len(unreadable)} conf file(s) unreadable: " + "; ".join(unreadable),
            "Fix permissions so the purity check covers every conf")
    if misplaced:
        res.add(
            "Nginx dir purity", "FAIL",
            "non-nginx conf(s) in ops/install/deploy/nginx/: " + ", ".join(misplaced)
            + " (fail2ban filter marker detected)",
            "Move to ops/install/deploy/fail2ban/filter.d/ and update install-nginx-full.sh BADBOTS_CONF path",
        )
    else:
        res.add("Nginx dir purity", "PASS", "all confs in ops/install/deploy/nginx/ are nginx configs")
    return


def check_langfuse_observability(res):
    """Langfuse observability: version drift + scoring pipeline freshness.

    Surfaces two silent failures observed 2026-08-11:
    1. Version drift — the repo compose pinned langfuse/langfuse:3.207.0
       (commit ded38883) but the running container stayed on 3.206.0 for
       days because `docker compose restart` does not re-read configs or
       pull new images (documented pitfall). The old image ignored the
       traceId query filter on /api/public/scores.
    2. Dead scoring pipeline — agent-llm-judge-scorer posted only 4 scores
       (all 2026-08-02) while the cron reported last_status: ok, because
       the public scores API ignores traceId params (langfuse issue #11121)
       so every trace looked "already scored". The scorer auto-quieted and
       the scheduler recorded green.

    Orchestrator-only (Langfuse is orchestrator-only). Skips quietly when
    Langfuse is not installed on this host or docker is unreachable.
    """
    if AGENT_ROLE != "orchestrator":
        return
    compose_file = HOME / "langfuse" / "docker-compose.yml"
    if not compose_file.is_file():
        res.add("Langfuse observability", "INFO",
                "langfuse stack not installed on this host — skipping")
        return

    def _docker(args):
        """Run docker, retrying through sg if the user lacks the docker group."""
        out, rc = run(["docker"] + args, timeout=15)
        if rc == 0 and out:
            return out
        sg_cmd = " ".join(["docker"] + [shlex.quote(a) for a in args])
        out2, rc2 = run(["sg", "docker", "-c", sg_cmd], timeout=15)
        return out2 if rc2 == 0 else ""

    # 1. Version drift: running web image vs compose-pinned tag
    running = _docker(["ps", "--filter", "name=langfuse-langfuse-web-1",
                       "--format", "{{.Image}}"]).strip()
    pinned = ""
    for line in compose_file.read_text(errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("image: langfuse/langfuse:") and "worker" not in line:
            pinned = line.split(":", 2)[-1].strip()
            break
    running_tag = running.rsplit(":", 1)[-1] if ":" in running else running
    if running and pinned:
        if running_tag != pinned:
            res.add("Langfuse version", "WARN",
                    f"running {running} but compose pins langfuse:{pinned}",
                    "cd ~/langfuse && docker compose down && docker compose up -d "
                    "(docker compose restart does NOT re-read configs or pull new images)")
        else:
            res.add("Langfuse version", "PASS", f"running {running} matches compose pin")
    elif running:
        res.add("Langfuse version", "INFO",
                f"langfuse running {running} — compose pin not parseable, skipping")

    # 2. Scoring pipeline freshness: scores should exist and be recent
    scores_n = _docker(["exec", "langfuse-clickhouse-1", "clickhouse-client", "--query",
                        "SELECT count() FROM default.scores"]).strip()
    traces_n = _docker(["exec", "langfuse-clickhouse-1", "clickhouse-client", "--query",
                        "SELECT count() FROM default.traces"]).strip()
    scores_age = _docker(["exec", "langfuse-clickhouse-1", "clickhouse-client", "--query",
                          "SELECT round(dateDiff('day', max(timestamp), now())) "
                          "FROM default.scores WHERE timestamp > 0"]).strip()
    traces_age = _docker(["exec", "langfuse-clickhouse-1", "clickhouse-client", "--query",
                          "SELECT round(dateDiff('day', max(timestamp), now())) "
                          "FROM default.traces WHERE timestamp > 0"]).strip()
    try:
        s_n, t_n = int(scores_n or -1), int(traces_n or -1)
        s_age = int(float(scores_age)) if scores_age else None
        t_age = int(float(traces_age)) if traces_age else None
    except ValueError:
        res.add("Langfuse scoring", "INFO",
                "clickhouse counts not readable — skipping freshness check")
        return
    if s_n < 0 or t_n < 0:
        res.add("Langfuse scoring", "INFO",
                "clickhouse langfuse tables unreachable — skipping freshness check")
        return
    if t_n > 0 and s_n == 0:
        res.add("Langfuse scoring", "WARN",
                f"{t_n} traces recorded but 0 scores — LLM-judge pipeline produced nothing",
                "Check agent-llm-judge-scorer cron output; the public scores API ignores "
                "traceId filters (langfuse issue #11121) so the scorer must build the "
                "scored-trace set from name=overall, not per-trace queries")
        return
    if s_age is not None and t_age is not None and t_age <= 7 and s_age > 7:
        res.add("Langfuse scoring", "WARN",
                f"no scores in {s_age}d while traces flowed {t_age}d ago — judge pipeline stale",
                "Check agent-llm-judge-scorer: run it manually, verify the judge model "
                "responds, and confirm scores POST to /api/public/scores")
    elif s_n > 0:
        res.add("Langfuse scoring", "PASS",
                f"{s_n} scores, newest {s_age}d old, traces newest {t_age}d old")

    # ── ClickHouse system database bloat check ──
    # Detects when system.trace_log (or other system tables) have grown
    # unbounded due to sampling profiler or missing TTL. See kustos cisnet02:
    # 48G trace_log / 55G system db from default 10ms profiler.
    system_bytes = _docker([
        "exec", "langfuse-clickhouse-1", "clickhouse-client", "--query",
        "SELECT sum(bytes_on_disk) FROM system.parts WHERE database='system'"
    ]).strip()
    try:
        sys_mb = int(system_bytes) // (1024 * 1024) if system_bytes else 0
        if sys_mb > 5120:  # 5 GB threshold
            res.add("ClickHouse system db", "WARN",
                    f"system database is {sys_mb} MB — "
                    "the sampling profiler or missing TTL may be causing unbounded growth",
                    "Fix: disable query_profiler in 03-profile-defaults.xml, restart "
                    "clickhouse, then TRUNCATE oversized system tables. "
                    "See: ops/install/deploy/README-langfuse-clickhouse.md")
        elif sys_mb > 2000:  # 2 GB — getting large but not critical
            res.add("ClickHouse system db", "INFO",
                    f"system database is {sys_mb} MB — monitor; may need truncation")
        else:
            res.add("ClickHouse system db", "PASS",
                    f"system database is {sys_mb} MB")
    except (ValueError, TypeError):
        res.add("ClickHouse system db", "INFO",
                "system database size not readable — skipping")
    return


def _restraint_resolves(restraint) -> tuple:
    """Resolve a guardrail-registry restraint string to (exists: bool, reason).

    Accepts four artifact kinds, each resolved against a real on-disk artifact:
      doctor:<check_fn>   — a check_* function defined in this module
      hook:<name>         — a hook file under ops/scripts/ or a hooks dir
      skill:<name>        — a skill directory under repo or hermes skills
      enforcer:<name>     — a token present in the governance-enforcer plugin
    """
    restraint = (restraint or "").strip()
    if not restraint:
        return (False, "empty restraint")
    if ":" not in restraint:
        return (False, f"missing kind prefix ({restraint!r})")
    kind, _, name = restraint.partition(":")
    name = name.strip()
    if not name:
        return (False, f"empty artifact name ({restraint!r})")

    if kind == "doctor":
        fn = globals().get(name)
        if callable(fn):
            return (True, f"doctor check {name!r}")
        return (False, f"doctor check {name!r} not defined in checks.py")

    if kind == "hook":
        for base in (FLEET_REPO / "ops" / "scripts", FLEET_DEPLOY_HOME / "hooks", HERMES_HOME / "hooks"):
            if (base / name).exists():
                return (True, f"hook {name!r}")
        return (False, f"hook {name!r} not found")

    if kind == "skill":
        for base in (FLEET_REPO / "skills", HERMES_HOME / "skills"):
            if (base / name).is_dir():
                return (True, f"skill {name!r}")
            if base.is_dir():
                try:
                    for sub in base.iterdir():
                        if sub.is_dir() and (sub / name).is_dir():
                            return (True, f"skill {name!r}")
                except OSError:
                    continue
        return (False, f"skill {name!r} not found")

    if kind == "enforcer":
        enforcer = HERMES_HOME / "plugins" / "governance-enforcer" / "__init__.py"
        if enforcer.exists():
            try:
                if name in enforcer.read_text(encoding="utf-8", errors="replace"):
                    return (True, f"enforcer {name!r}")
            except OSError:
                pass
        return (False, f"enforcer {name!r} not found")

    return (False, f"unknown restraint kind {kind!r}")


def check_restraint_registry(res: "Results") -> None:
    """Every documented failure mode must name a restraint that actually exists.

    Story M1 (goring ox): once a propensity is documented with a `restraint`,
    deploying without that restraint present is the culpable act. This check
    walks docs/guardrail-registry.json and FAILs any class whose `restraint`
    does not resolve to a real artifact on disk (doctor/hook/skill/enforcer).
    """
    registry = FLEET_REPO / "docs" / "guardrail-registry.json"
    if not registry.exists():
        res.add("Restraint registry", "WARN",
                "guardrail-registry.json not found — restraint presence unchecked",
                "Run: git pull && fleet-update.sh (restore docs/guardrail-registry.json)")
        return
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        res.add("Restraint registry", "FAIL",
                f"cannot parse guardrail-registry.json: {e}",
                "Fix the JSON syntax in docs/guardrail-registry.json")
        return

    classes = data.get("classes", {}) if isinstance(data, dict) else {}
    if not isinstance(classes, dict):
        res.add("Restraint registry", "FAIL", "'classes' is not an object",
                "Fix docs/guardrail-registry.json structure")
        return

    missing = []
    for name, cls in classes.items():
        if not isinstance(cls, dict):
            missing.append(f"{name}: class entry is not an object")
            continue
        ok, reason = _restraint_resolves(cls.get("restraint"))
        if not ok:
            missing.append(f"{name}: {reason}")

    if missing:
        res.add("Restraint registry", "FAIL",
                f"{len(missing)} class(es) with unresolvable restraint: " + "; ".join(missing[:6]),
                "Name a real artifact (doctor:/hook:/skill:/enforcer:) in each restraint")
    else:
        res.add("Restraint registry", "PASS",
                f"all {len(classes)} classes name a present restraint")


def _find_unjustified_indefinite(grants) -> list:
    """Return agent_names whose grant is indefinite (expires_at NULL) with no
    named justifier (config.indefinite_justification or labels.indefinite).

    Power expires by default (Story M5 — Jubilee); an indefinite grant is a
    standing exception that must be justified by a named human decision.
    """
    unjustified = []
    for g in grants:
        if not isinstance(g, dict):
            continue
        if g.get("expires_at") not in (None, ""):
            continue
        config = g.get("config") or {}
        labels = g.get("labels") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except (json.JSONDecodeError, TypeError):
                config = {}
        if isinstance(labels, str):
            try:
                labels = json.loads(labels)
            except (json.JSONDecodeError, TypeError):
                labels = {}
        justified = bool(config.get("indefinite_justification")) or bool(labels.get("indefinite"))
        if not justified:
            unjustified.append(g.get("agent_name"))
    return unjustified


def _query_bus_grants():
    """Return bus.permissions rows as dicts (agent_name, expires_at, config,
    labels) via the orchestrator Postgres container; None if unreachable."""
    sql = (
        "SELECT agent_name, expires_at, COALESCE(config::text, '{}'), "
        "COALESCE(labels::text, '{}') FROM bus.permissions"
    )
    out, rc = run(
        ["docker", "exec", "-i", "mycortex-postgres", "psql",
         "-U", "mycortex", "-d", "mycortex", "-t", "-A", "-F", "|", "-c", sql],
        timeout=15,
    )
    if rc != 0 or not out:
        return None
    grants = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 2:
            continue
        g = {"agent_name": parts[0].strip(), "expires_at": parts[1].strip() or None}
        if len(parts) >= 3:
            g["config"] = parts[2].strip()
        if len(parts) >= 4:
            g["labels"] = parts[3].strip()
        grants.append(g)
    return grants


def check_bus_grant_expiry(res: "Results") -> None:
    """Warn on any bus grant that is indefinite (expires_at NULL) with no
    named justifier — the Jubilee rule: power expires by default."""
    grants = _query_bus_grants()
    if grants is None:
        res.add("Bus grant expiry", "SKIP",
                "bus.permissions not queryable (orchestrator host only?)")
        return
    unjustified = _find_unjustified_indefinite(grants)
    if unjustified:
        res.add("Bus grant expiry", "WARN",
                f"{len(unjustified)} indefinite grant(s) without a justifier: "
                + ", ".join(unjustified[:6]),
                "Set expires_at on the grant, or add a config.indefinite_justification note")
    else:
        res.add("Bus grant expiry", "PASS",
                "no indefinite grants without a named justifier")


def check_fleet_gateway(res: "Results") -> None:
    """fleet-gateway: the deployed daemon imports hermetically (no Hermes on
    the path) and its config + systemd unit carry no hermes-gateway dependency.
    Serving without the incumbent harness is the whole point of the gateway."""
    scripts = HOME / ".steadfaste-fleet" / "scripts"
    if not (scripts / "fleet_gateway").is_dir():
        res.add("fleet-gateway", "SKIP", "package not deployed")
        return
    probe = ("import sys; sys.path.insert(0, %r); "
             "from fleet_gateway.daemon import build_gateway; "
             "from fleet_gateway.hermes_backend import HermesBackend"
             % str(scripts))
    try:
        p = subprocess.run([sys.executable, "-I", "-c", probe],
                           capture_output=True, text=True, timeout=30)
    except Exception as exc:  # pragma: no cover - environment failure
        res.add("fleet-gateway", "WARN", f"import probe failed to run: {exc}")
        return
    if p.returncode != 0:
        res.add("fleet-gateway", "FAIL",
                f"daemon does not import hermetically: {p.stderr.strip()[-200:]}",
                "run fleet-update.sh")
        return
    # one config per agent: gateway-<agent>.yaml (+ the old name until renamed)
    cfg_paths = sorted(p for p in (HOME / ".steadfaste-fleet").glob("gateway*.yaml")
                       if ".example" not in p.name)
    if not cfg_paths:
        res.add("fleet-gateway", "WARN", "no gateway config found (gateway-<agent>.yaml)")
        return
    for cfg in cfg_paths:
        try:
            if not json.loads(cfg.read_text()).get("bots"):
                res.add("fleet-gateway", "WARN", f"{cfg.name} has no bots")
                return
        except Exception as exc:
            res.add("fleet-gateway", "FAIL", f"{cfg.name} invalid: {exc}")
            return
    unit_dir = HOME / ".config" / "systemd" / "user"
    units = sorted(unit_dir.glob("fleet-gateway*.service"))
    for unit in units:
        if not unit.is_file():
            continue
        directives = [ln for ln in unit.read_text().splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#")]
        if any("hermes-gateway" in ln for ln in directives):
            res.add("fleet-gateway", "FAIL",
                    f"{unit.name} depends on hermes-gateway.service (breaks independence)")
            return
    res.add("fleet-gateway", "PASS",
            "daemon imports hermetically; config(s) + units independent of hermes-gateway")


def check_fleet_env(res: "Results") -> None:
    """The ONE canonical fleet env: ~/steadfaste-fleet/.env.

    Since the 2026-10 single-env refactor every script reads that file, so a
    missing or misplaced env silently degrades the whole host. The deploy dir
    holds a SANCTIONED back-compat symlink (~/.steadfaste-fleet/.env → the
    canonical) so legacy readers keep resolving the same file. Catches the two
    historical traps: a REAL file (not a symlink) at the deploy-dir .env path —
    once a stray symlink to ~/langfuse/.env — and a leftover retired
    fleet-bus.conf that is not the sanctioned symlink.
    """
    canon = HOME / "steadfaste-fleet" / ".env"
    deploy_env = FLEET_DEPLOY_HOME / ".env"
    legacy = FLEET_DEPLOY_HOME / "fleet-bus.conf"

    if not canon.exists() and not legacy.exists() and not deploy_env.exists():
        res.add("fleet env", "SKIP", "no fleet env on this host (not installed)")
        return

    problems = []
    if not canon.exists():
        problems.append("canonical ~/steadfaste-fleet/.env is MISSING")
    elif (canon.stat().st_mode & 0o777) != 0o600:
        problems.append(
            f"~/steadfaste-fleet/.env perms {oct(canon.stat().st_mode & 0o777)} (want 600)")
    # The deploy-dir .env is the sanctioned back-compat symlink. A real file at
    # that path is unowned (historically a stray symlink to ~/langfuse/.env).
    if deploy_env.exists() and not deploy_env.is_symlink():
        problems.append("~/.steadfaste-fleet/.env is a REAL file, not the sanctioned symlink")
    elif deploy_env.is_symlink():
        try:
            if deploy_env.resolve() != canon.resolve():
                problems.append("~/.steadfaste-fleet/.env symlink points elsewhere")
        except OSError:
            problems.append("~/.steadfaste-fleet/.env symlink is broken")
    elif canon.exists():
        problems.append("~/.steadfaste-fleet/.env symlink is MISSING (run consolidate-env.sh)")
    # fleet-bus.conf is retired (2026-10-17 rename to .env). A leftover real
    # file is a conflict; a leftover symlink to the canonical is inert-but-stale.
    if legacy.exists() and not legacy.is_symlink():
        problems.append("retired ~/.steadfaste-fleet/fleet-bus.conf is a real file — remove it")
    elif legacy.is_symlink():
        try:
            if legacy.resolve() != canon.resolve():
                problems.append("retired fleet-bus.conf symlink points elsewhere")
            else:
                problems.append("retired fleet-bus.conf symlink remains — remove it")
        except OSError:
            problems.append("retired fleet-bus.conf symlink is broken")

    # Release 2 (2026-11-13) made FLEET_* the ONLY spelling. A surviving CORTEX_ line in
    # either env file is a half-migrated host: the deploy converts .env on every update, so
    # a hit here means the conversion did not run, or something re-created the line.
    _legacy_env_re = re.compile(r"^(CORTEX_[A-Z0-9_]+)=")
    for _env_label, _env_path in (("~/steadfaste-fleet/.env", canon),
                                  ("~/.steadfaste-fleet/agent.env", FLEET_DEPLOY_HOME / "agent.env")):
        if not _env_path.is_file():
            continue
        try:
            _lines = _env_path.read_text(errors="replace").splitlines()
        except OSError:
            problems.append(f"{_env_label} could not be read")
            continue
        _legacy = sorted({m.group(1) for m in map(_legacy_env_re.match, _lines) if m})
        if _legacy:
            problems.append(f"{_env_label} carries retired env name(s): {', '.join(_legacy)}")

    if problems:
        res.add("fleet env", "FAIL", "; ".join(problems),
                "FLEET_* is the only spelling since release 2 — run fleet-update.sh "
                "(it converts .env and strips agent.env), or "
                "bash ~/.steadfaste-fleet/scripts/consolidate-env.sh")
    else:
        res.add("fleet env", "PASS",
                "canonical ~/steadfaste-fleet/.env present (600); "
                "~/.steadfaste-fleet/.env is the sanctioned symlink; fleet-bus.conf retired")


def check_paused_cron_reasons(res) -> None:
  """Every paused cron must say WHY it is paused.

  ``hermes cron pause <id>`` takes no reason, so an auto-pause left ``paused_reason``
  empty and an operator reading the cron list could not tell a deliberate stop from
  an abandoned job (measured 2026-10-14: three paused jobs on this host, none with a
  reason, two of them auto-paused by the failure watchdog). The reason may live in
  either of the two sanctioned places:

    * ``jobs.json`` ``paused_reason`` — written by ``cronjob create paused=true``
    * the job's durable notepad (``<hermes home>/cron/notepad.db``, key
      ``paused_reason``) — where ``agent-cron-failure-watchdog`` records the alert it
      delivered, and which the CLI writes via
      ``hermes cron notepad <job_id> set paused_reason "<why>"``

  A paused job with NEITHER is a WARN: the pause is real and the explanation is
  missing. Reporting it is the point — the state exists either way, so the check is
  not inventing a problem, it is refusing to let an unexplained pause read as normal.
  """
  if not JOBS_FILE.exists():
    res.add("Paused crons: reason", "INFO", f"no cron file at {JOBS_FILE}")
    return
  try:
    data = json.loads(JOBS_FILE.read_text())
  except (json.JSONDecodeError, OSError) as e:
    res.add("Paused crons: reason", "WARN", f"could not read {JOBS_FILE.name}: {e}")
    return

  jobs = data.get("jobs", []) if isinstance(data, dict) else data
  paused = [j for j in jobs if isinstance(j, dict)
            and (j.get("paused_at") or not j.get("enabled", True))]
  if not paused:
    res.add("Paused crons: reason", "PASS", "no paused crons")
    return

  notepad_reasons = _notepad_paused_reasons({str(j.get("id") or "") for j in paused})
  if notepad_reasons is None:
    # COULD NOT VERIFY is a THIRD outcome (2026-10-14, external review): swallowing the
    # read error made the helper return an empty set, so a corrupt or locked store
    # reported EVERY paused job as unexplained — a flood of false WARNs pointing the
    # reader at `hermes cron notepad` for reasons that are recorded and merely
    # unreadable. Name the store and stop; the store is the thing to fix.
    res.add(
      "Paused crons: reason", "WARN",
      f"COULD NOT VERIFY the reason for {len(paused)} paused cron(s): the durable "
      f"notepad store at {_notepad_db()} could not be read (corrupt, locked, or not a "
      f"database). jobs.json was readable, so any paused_reason recorded there still "
      f"counts — this says the OTHER store is unverified, not that the pauses are wrong.",
      fix=f"Inspect or repair the store: sqlite3 {_notepad_db()} '.tables' — a readable "
          f"store with no cron_notepad rows means the reasons were never recorded, which "
          f"the next run of this check will report as unexplained.",
    )
    return

  unexplained = []
  for job in paused:
    if str(job.get("paused_reason") or "").strip():
      continue
    if str(job.get("id") or "") in notepad_reasons:
      continue
    unexplained.append(str(job.get("name") or job.get("id") or "?"))

  if unexplained:
    shown = ", ".join(unexplained[:5])
    more = f" (+{len(unexplained) - 5} more)" if len(unexplained) > 5 else ""
    res.add(
      "Paused crons: reason", "WARN",
      f"{len(paused)} paused cron(s), {len(unexplained)} with NO recorded reason: {shown}{more}",
      fix='Record why, so a deliberate stop is distinguishable from an abandoned job: '
          'hermes cron notepad <job_id> set paused_reason "<why, and how to resume>" '
          '— or resume it with: hermes cron resume <job_id>',
    )
    return

  res.add("Paused crons: reason", "PASS",
          f"all {len(paused)} paused cron(s) carry a recorded reason")


def _notepad_db() -> Path:
  """The cron notepad store this host uses."""
  return HERMES_HOME / "cron" / "notepad.db"


def _notepad_paused_reasons(job_ids: set[str]) -> set[str] | None:
  """Job ids whose durable notepad holds a ``paused_reason``.

  Reads the cron notepad DB read-only. Returns:

    * a set - the store was READ (possibly empty; an absent db legitimately means
      "no reasons recorded", because a host that never wrote a notepad has none);
    * ``None`` - the store could NOT be read, which is a DIFFERENT outcome from
      "no reasons". The caller reports it as COULD NOT VERIFY instead of letting a
      corrupt store turn every paused job into a false "no recorded reason" WARN.
  """
  db = _notepad_db()
  if not db.exists() or not job_ids:
    return set()
  out: set[str] = set()
  try:
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
      rows = con.execute(
        "SELECT job_id FROM cron_notepad WHERE key='paused_reason' "
        "AND value IS NOT NULL AND trim(value)<>''").fetchall()
    finally:
      con.close()
  except Exception:
    return None
  for (job_id,) in rows:
    if str(job_id) in job_ids:
      out.add(str(job_id))
  return out


_REAP_SAME_CALL_S = 5  # a reap and the lock written by the same begin_change call


def _reopened_after_reap(cycle_ts, reason, lock_started, newer_cycle_ts=()) -> bool:
  """True when the lock began after the reap, so the old close stays true.

  The reap moment is the cycle's timestamp plus the age the reaper recorded. A TARGETED
  reap (begin_change restarting the same task) records no age, so there the evidence is a
  LATER cycle by the same session for the same task, opened with the current lock: a
  session that restarted a task has such a cycle, a forged claim does not.
  Anything unreadable answers False, which keeps the contradiction reported.
  """
  def parse(v):
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

  try:
    created, started = parse(cycle_ts), parse(lock_started)
    age = re.search(r"cycle age (\d+)s", str(reason or ""))
    if age:
      reaped = created + timedelta(seconds=int(age.group(1)))
      if started > reaped:
        return True
      # begin_change reaps the stale cycle and writes the new lock in one call, and both
      # times are whole seconds, so a reopen can show the lock in the same second as the
      # reap. Only there does a cycle of the new run count as the evidence.
      if reaped - started > timedelta(seconds=_REAP_SAME_CALL_S):
        return False
    # A cycle of the restarted run is written with the lock (seconds either side).
    return any(parse(t) > created and parse(t) >= started - timedelta(seconds=120)
               for t in newer_cycle_ts)
  except ValueError:
    return False


def check_orphan_cycle_resolution(res) -> None:
  """Orphan-cycle resolution (2026-10-02, Luke): "there should be no open cycles
  ... i want honesty and doing things the right way".

  Two properties, re-verified here rather than asserted:

  1. `closed` stays distinguishable from `judged`. The reaper writes an explicit
     unscored_reason tagged [orphan-reaper] instead of a bare MOVE_ON, so an
     abandoned cycle can never be counted as a judged one. Rows the OLD reaper
     closed (bare MOVE_ON, trace only in outcome_note) are REPORTED so they are
     seen rather than silently read as judged.

  2. The reaper's claim is CORROBORATED by a contradiction that cannot happen
     honestly: a reaper-closed cycle whose OWN session still holds a live lock for
     the SAME task. A session cannot abandon a task while holding its lock, so
     that combination is a false abandonment claim. Deliberately NOT checking
     merely "the task holds no lock now" — a task resumed after abandonment
     legitimately holds a new lock and the old close stays true; session identity
     is what makes the test decisive rather than noisy. The same session may
     also reopen a task whose lock had lapsed: a lock started after the reap is
     not a contradiction.
  """
  db = FLEET_DEPLOY_HOME / "data" / "loop-governance.db"
  if not db.exists():
    res.add("Orphan-cycle resolution", "INFO",
            f"no governance DB at {db} — nothing to corroborate")
    return
  try:
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
      reaped = con.execute(
          "SELECT id, task_id, session_id, timestamp, unscored_reason "
          "FROM loop_cycles WHERE unscored_reason LIKE ?",
          (ORPHAN_REAPER_TAG + "%",),
      ).fetchall()
      legacy = con.execute(
          "SELECT id, task_id FROM loop_cycles "
          "WHERE (unscored_reason IS NULL OR trim(unscored_reason)='') "
          "AND outcome_note LIKE '%auto-resolved by governance MCP%'"
      ).fetchall()
      agent_unscored = con.execute(
          "SELECT count(*) FROM loop_cycles WHERE unscored_reason IS NOT NULL "
          "AND trim(unscored_reason)<>'' AND unscored_reason NOT LIKE ?",
          (ORPHAN_REAPER_TAG + "%",),
      ).fetchone()[0]
    finally:
      con.close()
  except Exception as e:
    res.add("Orphan-cycle resolution", "WARN", f"could not read {db.name}: {e}")
    return

  # Live locks, mirroring the gate's semantics: an unparseable lock file is
  # possibly mid-write → skip it, never guess at its contents.
  _terminal = {"completed", "cancelled"}
  live: dict[tuple[str, str], str] = {}  # (session, task) -> lock started_at
  for lf in sorted((FLEET_DEPLOY_HOME / "state").glob(".governance-*.json")):
    try:
      d = json.loads(lf.read_text())
    except (OSError, ValueError):
      continue
    if d.get("task_id") and d.get("status") not in _terminal:
      live[(str(d.get("session_id") or ""), str(d["task_id"]))] = str(d.get("started_at") or "")

  def _newer(cid, task, sess):
    """Timestamps of later cycles by the same session for the same task."""
    try:
      c2 = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
      try:
        return [r[0] for r in c2.execute(
            "SELECT timestamp FROM loop_cycles WHERE id>? AND task_id=? AND session_id=?",
            (cid, task, sess))]
      finally:
        c2.close()
    except Exception:
      return []

  contradictions = [
      (cid, task, sess) for cid, task, sess, ts, reason in reaped
      if (str(sess or ""), str(task)) in live
      and not _reopened_after_reap(ts, reason, live[(str(sess or ""), str(task))],
                                   _newer(cid, task, sess))
  ]
  if contradictions:
    shown = ", ".join(f"#{c}({t})" for c, t, _ in contradictions[:5])
    res.add("Orphan-cycle resolution", "FAIL",
            f"{len(contradictions)} reaper-closed cycle(s) claim an abandoned task that the SAME "
            f"session still holds a live lock for — a false abandonment claim: {shown}",
            fix="A session cannot abandon a task while holding its lock. Compare each "
                "unscored_reason's provenance in loop-governance.db against the lock files "
                "before trusting any unscored close.")
    return

  detail = (f"{len(reaped)} reaper-closed (unscored, tagged) · "
            f"{agent_unscored} agent-declared unscored close(s)")
  if legacy:
    ids = ", ".join(f"#{c}" for c, _ in legacy[:5])
    res.add("Orphan-cycle resolution", "INFO",
            f"{detail}; {len(legacy)} legacy row(s) closed by the OLD reaper carry a bare MOVE_ON "
            f"and are NOT judged: {ids}")
  else:
    res.add("Orphan-cycle resolution", "PASS",
            f"{detail} — no bare MOVE_ON left behind by the reaper")

def check_repo_local_cortex_dir(res):
  """The fleet repo must NOT carry a .steadfaste-fleet/ directory.

  Why this is a check and not a comment: this directory was removed on
  2026-10-07 precisely because, inside ~/steadfaste-fleet, its name shadows the
  RUNTIME directory ~/.steadfaste-fleet — so a governance marker written into it was
  indistinguishable from legitimate repo state, and it made the repo a source of
  the deploy it was supposed to consume.

  It then REAPPEARED as an empty directory, and nothing reported it. Root cause
  was the pre-fix marker writer: both loop-gov-mcp.py and the enforcer wrote
  <repo>/.steadfaste-fleet/.governance-lock, and their DEPLOYED files were fixed
  while the RUNNING processes still held the old revision (deploy != load), so
  every lock acquisition in that window recreated it. Once the gateway restarted
  the writers stopped — but only a hand audit noticed the residue.

  So: FAIL if the directory exists at all, and say what is inside it. A FAIL is
  correct rather than harsh — its presence means something is writing repo-local
  governance state, which is the thing the removal was for.

  The .gitignore rules that once hid this path are gone on purpose: unignored, a
  recurrence also shows up as untracked, which is how it was caught.
  """
  stray = FLEET_REPO / ".steadfaste-fleet"
  if not stray.exists():
    res.add("Repo-local .steadfaste-fleet", "PASS", "absent — correct for the fleet repo")
    return
  try:
    entries = sorted(p.name for p in stray.iterdir())
  except OSError as e:                                  # unreadable is not "clean"
    res.add("Repo-local .steadfaste-fleet", "FAIL",
            f"exists at {stray} but is unreadable: {e}",
            "Investigate permissions; treat as present")
    return
  marker = stray / ".governance-lock"
  detail = f"exists at {stray}"
  detail += f" — contains: {', '.join(entries)}" if entries else " — empty"
  fix = ("Remove it: `rm -rf " + str(stray) + "`. Then find the writer — a "
         "repo-local lock means an MCP/enforcer process is still running pre-fix "
         "code (deploy != load: restart the gateway).")
  if marker.exists():
    detail += " — CONTAINS .governance-lock, so governance state is being written inside the repo"
  res.add("Repo-local .steadfaste-fleet", "FAIL", detail, fix)


def check_review_provenance(res) -> None:
  """Every review artifact must declare provenance; an unrecorded review is not evidence.

  Operator-directed enforcement (2026-10-14). An agent can call a model from a scratch script and
  write the reply up as a review — the enforcer audits tool calls, and an HTTP request from a
  subprocess is not one. The rule enforced here is about the ARTIFACT: a docs/evidence file that
  presents itself as a review must either point at a row in `adversarial_reviews` (and that row must
  exist) or declare `provenance: advisory`. Undeclared ones FAIL, which blocks the push for every
  agent on this host — the doctor is the enforcement point, not a note in a skill.

  The rule lives in ops/scripts/quality/review-provenance-check.py so it can be run standalone
  before committing and exercised hermetically by tests; this check is the enforcement wrapper.
  """
  import subprocess
  name = "Review provenance"
  candidates = [
      Path.home() / ".steadfaste-fleet" / "scripts" / "review-provenance-check.py",
      Path(__file__).resolve().parents[3] / "scripts" / "quality" / "review-provenance-check.py",
  ]
  script = next((c for c in candidates if c.is_file()), None)
  if script is None:
    res.add(name, "WARN",
            "COULD NOT VERIFY — review-provenance-check.py is not deployed on this host",
            "Deploy it (fleet-update.sh registers it) so review artifacts are checked")
    return
  repo = Path(__file__).resolve().parents[4]     # ops/scripts/manage/fleet_doctor -> repo root
  try:
    proc = subprocess.run([sys.executable, str(script), "--repo", str(repo)],
                          capture_output=True, text=True, timeout=60)
  except Exception as e:                         # never let the checker crash the doctor
    res.add(name, "WARN", f"COULD NOT VERIFY — checker failed to run: {e}")
    return
  out = (proc.stdout or "").strip().splitlines()
  tail = out[-1] if out else ""
  if proc.returncode == 0:
    res.add(name, "PASS", tail or "every review artifact declares its provenance")
  elif proc.returncode == 1:
    offenders = [l.strip() for l in out if l.strip().startswith(("docs/", "/"))]
    res.add(name, "FAIL",
            f"{len(offenders) or 'some'} review artifact(s) present a review with no provenance: "
            + "; ".join(offenders[:3]),
            "Add 'provenance: advisory' (not evidence) or "
            "'recorded-in: adversarial_reviews review_id=<id>' from a RECORDED review "
            "(ops/scripts/orch-bus/adversarial-review.py --cycle-id N --review)")
  else:
    res.add(name, "WARN",
            f"COULD NOT VERIFY ({proc.returncode}) — {tail}",
            "Resolve the reported cause; an unverified provenance check is not a pass")


def _harness_cli():
  """The `fleet` CLI: the DEPLOYED copy first (judge what RUNS), then the repo checkout.

  Every harness read goes through this command rather than through a local parse, so the
  doctor needs no PyYAML of its own — fleet-update.sh runs the doctor as a bare `python3`,
  and the CLI already resolves an interpreter that can read the registry.
  """
  # deployed: <deploy>/scripts/fleet is the launcher FILE; repo: the launcher is
  # ops/scripts/fleet/bin/fleet (ops/scripts/fleet itself is the package directory).
  return next((c for c in (FLEET_DEPLOY_HOME / "scripts" / "fleet",
                           FLEET_REPO / "ops" / "scripts" / "fleet" / "bin" / "fleet")
               if c.is_file()), None)


# Diagnostics the `fleet` CLI's interpreter resolver writes to stderr on every
# invocation. `_run_hc` merges the streams, so these can land in the middle of a
# command's own output; callers that read a verdict from it must skip them.
_CLI_DIAGNOSTIC_PREFIXES = ("python-with-module:",)


def _run_hc(*args):
  """Run `fleet <args...>`, returning (rc, combined output). No interpreter is chosen here:
  the CLI resolves its own, and its exit 3 = could not verify is passed through untouched.
  """
  cli = _harness_cli()
  if cli is None:
    return 1, "fleet CLI not found (checked the deployed and repo copies)"
  try:
    p = subprocess.run(["bash", str(cli), *args], capture_output=True, text=True,
                       timeout=120)
  except (OSError, subprocess.TimeoutExpired) as e:
    return 1, f"could not run {cli}: {e}"
  return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def _cli_own_lines(out):
  """The `fleet` CLI's OWN output lines, with interpreter-resolver diagnostics removed.

  `_run_hc` merges stdout and stderr into one string on purpose — the caller
  judges what RUNS, and a failure line may be on either stream. But the
  interpreter resolver writes a fixed notice to stderr on EVERY invocation
  ("python-with-module: ignoring inherited PYTHONPATH/PYTHONHOME ..."), so a
  caller that reads a verdict from the tail of the merged text reads that notice
  as the verdict. Drop the diagnostics the resolver is known to emit; anything
  else is the command's own output and is kept.
  """
  return [l for l in (out or "").splitlines()
          if not l.startswith(_CLI_DIAGNOSTIC_PREFIXES)]


def _run_harness_list():
  """The registry in machine-readable form, from `fleet harness list --json`."""
  return _run_hc("harness", "list", "--json")


def _run_harness_verify(name):
  """`fleet harness verify <name>` — the command an operator runs, nothing bespoke."""
  return _run_hc("harness", "verify", name)


def _harness_presence(h: dict):
  """(kind, detail) for one registry entry: present / absent / unsupported / undeclared.

  Presence comes from the registry's own `presence:` list — paths (a leading ~ is
  expanded) and `cmd:<name>` entries resolved on PATH. The doctor holds NO per-harness
  knowledge of its own: it drives the registry, which is the single source of what a
  harness needs and where it shows up on a host.
  """
  import shutil
  entries = h.get("presence") or []
  if not isinstance(entries, list):
    entries = [entries]
  for entry in entries:
    if not isinstance(entry, str):
      continue
    if entry.startswith("cmd:"):
      if shutil.which(entry[4:].strip()):
        return "present", f"{entry} resolves on PATH"
      continue
    if Path(os.path.expanduser(entry)).exists():
      return "present", f"{entry} exists"
  if entries:
    return "absent", ""
  # Nothing declared — TWO situations that must not look alike: a harness the registry
  # declares UNSUPPORTED (its own reason IS the answer), and one whose presence nobody
  # declared, where the check cannot do its job and that has to be visible.
  if h.get("layer") == "none" or h.get("status") == "blocked":
    reason = " ".join((h.get("why") or "").split())
    return "unsupported", reason[:200] or "declared unsupported in the registry"
  return "undeclared", ""


def check_harness_registry(res) -> None:
  """One line per DECLARED harness, judged by driving `fleet harness verify <name>`.

  The registry (ops/install/harnesses/registry.yaml) is the single source of harness
  knowledge and declares every coding agent the fleet supports. Judging them here, one
  line each, means a harness whose wiring rotted is visible instead of assumed: the
  alternative was hand-written logic for one harness, which says nothing about the rest.

  Three outcomes, kept distinct because each means something different:
    present + rc 0   -> PASS
    present + rc != 0 -> WARN, carrying the command that decides it
    present + rc 3   -> WARN "COULD NOT VERIFY" (no interpreter could import PyYAML —
                        its own outcome, NOT a broken harness)
    absent           -> SKIP ("not installed on this host"); a host without a harness is
                        not a fault, and SKIP is the un-counted status that keeps that
                        fact out of the undisposed list
    declared none    -> SKIP naming the registry's own reason, never "not installed"
    presence undeclared -> WARN "COULD NOT VERIFY": the check cannot do its job
  """
  name = "Harness registry"
  rc, out = _run_harness_list()
  if rc != 0:
    tail = out.splitlines()[-1] if out else f"exit {rc}"
    why = "no interpreter on this host could read the registry" if rc == 3 else tail
    res.add(name, "WARN", f"COULD NOT VERIFY — {why}",
            "Run: bash $HOME/.steadfaste-fleet/scripts/fleet harness list --json   "
            "(then fix what it reports)")
    return
  try:
    # The JSON OBJECT is the registry. `_run_hc` merges stderr into the same
    # string on purpose (the `verify` path reads the tail of it for its error
    # line), so the interpreter resolver's notice can trail the object — e.g.
    # "python-with-module: ignoring inherited PYTHONPATH/PYTHONHOME ...". A plain
    # json.loads over that merged text dies with "Extra data", which reported a
    # perfectly readable registry as unverifiable. raw_decode stops at the end of
    # the first value and ignores what follows; a view with NO parseable object
    # still raises and is reported unverifiable below.
    data, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
  except Exception as exc:                        # never let an unreadable view crash the run
    res.add(name, "WARN", f"COULD NOT VERIFY — the registry view was not parseable ({exc})",
            "Run: bash $HOME/.steadfaste-fleet/scripts/fleet harness list --json")
    return
  harnesses = data.get("harnesses") if isinstance(data, dict) else None
  if not isinstance(harnesses, list) or not harnesses:
    res.add(name, "WARN", "COULD NOT VERIFY — the registry declares no harnesses",
            "Restore the missing entries in ops/install/harnesses/registry.yaml")
    return
  # Resolve presence sequentially (fast, filesystem/PATH) — SKIP/WARN first.
  run_map = {}
  for h in harnesses:
    if not isinstance(h, dict):
      continue
    hname = str(h.get("name") or "<unnamed>")
    label = f"Harness ({hname})"
    kind, detail = _harness_presence(h)
    if kind == "unsupported":
      res.add(label, "SKIP", f"declared unsupported — {detail}")
      continue
    if kind == "absent":
      res.add(label, "SKIP",
              "not installed on this host (a host without a harness is not a fault)")
      continue
    if kind == "undeclared":
      res.add(label, "WARN",
              f"COULD NOT VERIFY — the registry declares no `presence:` for {hname}, so "
              "the doctor cannot tell whether it is installed",
              f"Add `presence:` for {hname} to ops/install/harnesses/registry.yaml")
      continue
    fix = (f"Run: fleet install {hname}   (wires it, then runs "
           f"`fleet harness verify {hname}`)")
    run_map[hname] = (label, detail, fix)

  if not run_map:
    return

  # The per-harness `fleet harness verify <name>` is a full interpreter +
  # presence + wiring check (multi-second each). Five harnesses were being
  # verified SEQUENTIALLY (~15s); they are independent subprocesses, so run
  # them concurrently. res.add all happens back on this thread after the
  # pool, so the shared Results list is never touched from worker threads.
  with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(run_map))) as ex:
    fut = {ex.submit(_run_harness_verify, hn): (hn, label, detail, fix)
           for hn, (label, detail, fix) in run_map.items()}
    for f in concurrent.futures.as_completed(fut):
      hn, label, detail, fix = fut[f]
      try:
        rc, out = f.result()
      except Exception as e:
        res.add(label, "WARN", f"verify raised {type(e).__name__}: {e}", fix)
        continue
      lines = _cli_own_lines(out)
      artifacts = [l for l in lines if l.startswith("artifact:")]
      verdict = lines[-1] if lines else f"exit {rc}"
      tail = f"{artifacts[-1]}; {verdict}" if artifacts else verdict
      if rc == 0:
        res.add(label, "PASS", f"{detail}; {tail}")
      elif rc == 3:
        res.add(label, "WARN",
                f"COULD NOT VERIFY — {hn} is installed but nothing on this host could "
                f"verify it: {tail}", fix)
      else:
        res.add(label, "WARN", tail, fix)


def check_harness_doc_conflicts(res):
  """Cross-client harness instruction files vs AGENTS.md canonical facts.

  The pre-migration -> steadfaste-fleet rename (940-file sweep, 2026-11-04)
  missed HOST-LEVEL harness files: ~/.claude/CLAUDE.md kept the retired
  pre-migration paths (~/hermes-cortex + ~/.hermes-cortex, STALE) until fixed
  manually (cycle #14213).
  This check enumerates the harness-owned instruction/config files and flags
  any that still carry a RETIRED canonical token contradicting AGENTS.md.
  Never auto-rewrites: these files are host/project-owned; the fix line names
  the canonical replacement. Plan: docs/design/harness-doc-conflict-check.md.
  """
  name = "Harness doc conflict"
  # The harness-owned files that carry identity / paths / canonical facts. Kept
  # as a small explicit list ON PURPOSE: the deliberate-keep files (the
  # pre-migration-token literals below, the enforcer's legacy-URL detection,
  # migration tools, docs/older + docs/evidence history) live elsewhere and
  # must not be swept — see docs/rename-followups-steadfaste-fleet.md.
  repo_files = [FLEET_REPO / "CLAUDE.md", FLEET_REPO / ".mcp.json"]
  host_files = [
    HOME / ".claude" / "CLAUDE.md",
    HOME / ".claude" / "settings.json",
    HOME / ".pi" / "agent" / "mcp.json",
    HOME / ".pi" / "agent" / "settings.json",
  ]
  # Retired canonical facts (the inverse of what AGENTS.md now states).
  # STALE-path literals by design: these are the pre-migration names the check
  # exists to detect in harness files — do not rename them.
  tokens = [
    (".hermes-cortex", "retired deployed-home path ~/.hermes-cortex (STALE)"),
    ("~/hermes-cortex", "retired repo path ~/hermes-cortex (STALE)"),
    ("Hermes Cortex", "retired product name"),
  ]
  def _conflicts(path):
    try:
      text = path.read_text(errors="replace")
    except OSError:
      return None
    return next((why for tok, why in tokens if tok in text), None)

  repo_hits = [(p.name, w) for p in repo_files if p.exists() and (w := _conflicts(p))]
  host_hits = [(p.name, w) for p in host_files if p.exists() and (w := _conflicts(p))]

  fix = ("Repoint to the canonical name/paths (repo ~/steadfaste-fleet, deployed "
         "home ~/.steadfaste-fleet) per docs/runbooks/fleet-local-dir-rename.md.")

  if repo_hits:
    res.add(name, "FAIL",
        "retired canonical facts in repo harness file(s): "
        + "; ".join(f"{n} ({w})" for n, w in repo_hits), fix)
  elif host_hits:
    res.add(name, "WARN",
        "retired canonical facts in host harness file(s): "
        + "; ".join(f"{n} ({w})" for n, w in host_hits), fix)
  else:
    res.add(name, "PASS", "harness instruction files carry no retired canonical facts")


# ── Source dir (plan §6) ────────────────────────────────────────────────────
# Advisory: it detects DRIFT (a record that moved, a clone that is not the canonical
# repo), not tampering — FU-1 owns hash-pinning. It writes nothing: the resolver runs
# in its read-only `doctor` mode.

# The repo-URL form the PII gate sanctions; compared after _normalise_remote.
CANONICAL_REMOTE_URL = "https://github.com/lukemcqueen/steadfaste-fleet.git"
SOURCE_DIR_BASELINE_FIX = ("verify this path is your steadfaste-fleet clone; the next update "
                           "records the baseline")


def _normalise_remote(url: str) -> str:
  """lowercase, strip scheme and user, git@h:p → h/p, strip .git and trailing /."""
  u = (url or "").strip().lower()
  u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u)
  u = re.sub(r"^[^@/]+@", "", u)
  if "://" not in url and re.match(r"^[^/:]+:(?!\d)", u):
    u = u.replace(":", "/", 1)
  u = u.rstrip("/")
  if u.endswith(".git"):
    u = u[:-4]
  return u.rstrip("/")


def _paths_inc():
  from .config import paths_inc
  return paths_inc()


def check_source_dir(res):
  """The recorded source dir: valid, the canonical repo, and matching its baseline."""
  name = "Source dir"
  inc = _paths_inc()
  if inc is None:
    res.add(name, "WARN", "COULD NOT VERIFY — paths.inc.sh not found",
            "Run: fleet update (deploys scripts/install/paths.inc.sh)")
    return
  deploy = Path(os.environ.get("FLEET_DEPLOY_HOME") or FLEET_DEPLOY_HOME)
  rec = deploy / "state" / "source-dir"
  base = deploy / "state" / "source-dir.install"
  fix_rec = ("rerun ops/install/install.sh (or quick-start.sh) from your clone, or fix or "
             f"remove {rec}")
  try:
    p = subprocess.run(["bash", str(inc), "resolve", "doctor"], capture_output=True,
                       text=True, timeout=30, stdin=subprocess.DEVNULL)
  except (OSError, subprocess.TimeoutExpired) as e:
    res.add(name, "WARN", f"COULD NOT VERIFY — {e}", fix_rec)
    return
  out = (p.stdout or "").strip()
  if p.returncode == 3:
    parts = out.split("\t")
    kind, val = (parts[1], parts[2]) if len(parts) >= 3 else ("record", out)
    fix = "unset FLEET_REPO" if kind == "FLEET_REPO" else fix_rec
    res.add(name, "WARN", f"{kind} {val} is not a steadfaste-fleet clone", fix)
    return
  if p.returncode != 0 or not out:
    res.add(name, "WARN", "no steadfaste-fleet clone found (no record, no default clone)",
            fix_rec)
    return
  src = out.splitlines()[-1]
  warns = []
  # Advisory: an unreadable record or a missing git binary is COULD NOT VERIFY (WARN),
  # never an exception out of the doctor.
  try:
    if not rec.is_file():
      warns.append((f"no record at {rec} (resolved {src})",
                    "the next update records it; " + fix_rec))
    elif not base.is_file():
      warns.append((f"{base.name} is missing (record: {rec.read_text().strip()})",
                    SOURCE_DIR_BASELINE_FIX))
    else:
      r, b = rec.read_text().strip(), base.read_text().strip()
      if r != b:
        warns.append((f"the record ({r}) differs from the install baseline ({b})",
                      "if you moved the clone on purpose, rerun install.sh/quick-start.sh "
                      "from it; otherwise " + fix_rec))
  except (OSError, UnicodeDecodeError) as e:
    res.add(name, "WARN", f"COULD NOT VERIFY — cannot read the source-dir record ({e})", fix_rec)
    return
  try:
    g = subprocess.run(["git", "-C", src, "remote", "get-url", "origin"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
  except (OSError, subprocess.TimeoutExpired) as e:
    res.add(name, "WARN", f"COULD NOT VERIFY — git could not read {src}'s origin ({e})",
            "install git, then rerun the doctor")
    return
  origin = (g.stdout or "").strip()
  allowed = {_normalise_remote(CANONICAL_REMOTE_URL)} | {_normalise_remote(x) for x in
                                  re.split(r"[\s,]+", os.environ.get("FLEET_CANONICAL_REMOTES", ""))
                                  if x}
  if g.returncode != 0 or not origin:
    warns.append((f"{src} has no origin remote — not a clone of the canonical repo",
                  "verify this path is your steadfaste-fleet clone, or list its remote in "
                  "FLEET_CANONICAL_REMOTES"))
  elif _normalise_remote(origin) not in allowed:
    warns.append((f"{src}'s origin {origin} is not the canonical repo ({CANONICAL_REMOTE_URL})",
                  "verify this path is your steadfaste-fleet clone, or list its remote in "
                  "FLEET_CANONICAL_REMOTES"))
  if not warns:
    res.add(name, "PASS", f"{src} (recorded, baseline matches, origin canonical)")
    return
  for detail, fix in warns:
    res.add(name, "WARN", detail, fix)


# ── Claude Code auto-mode rules: user scope stays repo-neutral ──────────────────
# The auto-mode checker reads `autoMode.environment` from ~/.claude/settings.json
# (user scope: EVERY repo on the host). An entry naming one repo's path or remote
# there describes that repo to the checker in every other repo too. Repo specifics
# belong in that repo's .claude/settings.local.json (project scope, kept out of
# commits by the global gitignore). READ-ONLY and never auto-fixed: these are the
# auto-mode checker's own rules, which the operator edits by hand on each host.
# Runbook: docs/runbooks/agent-fleet-update.md, "Claude Code auto-mode rules: keep
# repo specifics in project scope".
_AUTOMODE_REPO_PATTERNS = (
  re.compile(r"(?<![\w.-])/(?:Users|home)/[^/\s`'\"()]+/[^\s`'\"(),;]+"),            # a path in a home
  re.compile(r"(?<![\w-])[\w-]+(?:\.[\w-]+)+[:/][\w.-]+/[\w.-]+?(?:\.git)?(?![\w/.-])"),  # host:owner/repo
)
AUTOMODE_SCOPE_FIX = (
  "Move repo-specific autoMode.environment entries into that repo's "
  ".claude/settings.local.json (project scope; the global gitignore keeps it out of "
  "commits) and keep ~/.claude/settings.json repo-neutral — see "
  "docs/runbooks/agent-fleet-update.md, \"Claude Code auto-mode rules: keep repo "
  "specifics in project scope\". Edit by hand; the doctor never changes these rules.")


def automode_repo_specific_entries(entries) -> list:
  """The autoMode.environment entries that name a specific repo path or remote."""
  hits = []
  for e in entries if isinstance(entries, list) else []:
    if not isinstance(e, str):
      continue
    for pat in _AUTOMODE_REPO_PATTERNS:
      m = pat.search(e)
      if m:
        hits.append(m.group(0))
        break
  return hits


def check_claude_automode_scope(res):
  """User-scope Claude Code auto-mode rules name no specific repo (read-only)."""
  name = "Claude auto-mode scope"
  settings = Path(os.path.expanduser("~")) / ".claude" / "settings.json"
  if not settings.is_file():
    res.add(name, "SKIP", f"no {settings}")
    return
  try:
    data = json.loads(settings.read_text())
  except (OSError, ValueError) as e:
    res.add(name, "SKIP", f"cannot read {settings} ({type(e).__name__})")
    return
  auto = data.get("autoMode") if isinstance(data, dict) else None
  if not isinstance(auto, dict) or "environment" not in auto:
    res.add(name, "SKIP", "no autoMode.environment in user scope")
    return
  hits = automode_repo_specific_entries(auto.get("environment"))
  if hits:
    shown = ", ".join(sorted(set(hits))[:4])
    res.add(name, "WARN",
            f"{len(hits)} user-scope autoMode.environment entr{'y names' if len(hits) == 1 else 'ies name'} "
            f"a specific repo path or remote ({shown})", AUTOMODE_SCOPE_FIX)
    return
  res.add(name, "PASS", "user-scope autoMode.environment entries are repo-neutral")


# ── The fleet-owned MCP manifest (plan addendum M2) ─────────────────────────────
def _mcp_manifest_module():
  """The ONE manifest reader (ops/scripts/fleet/mcp_manifest.py — deployed
  scripts/mcp_manifest.py), the same module `fleet mcp verify` uses."""
  import importlib.util
  here = Path(__file__).resolve().parent                     # …/manage/fleet_doctor
  for c in (here.parents[1] / "fleet" / "mcp_manifest.py",    # repo: ops/scripts/fleet
            here.parents[1] / "mcp_manifest.py",              # deployed: scripts/
            FLEET_DEPLOY_HOME / "scripts" / "mcp_manifest.py"):
    if c.is_file():
      spec = importlib.util.spec_from_file_location("fleet_mcp_manifest", c)
      mod = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(mod)
      return mod
  return None


def check_mcp_manifest(res):
  """<deploy>/mcp/servers.json: present, every server resolved (FAIL → `fleet update`)."""
  name = "MCP manifest (servers.json)"
  mm = _mcp_manifest_module()
  if mm is None:
    res.add(name, "WARN", "COULD NOT VERIFY — mcp_manifest.py not found", "fleet update")
    return
  if not mm.deployed():
    res.add(name, "SKIP", "not deployed yet (no .steadfaste-deploy sentinel)")
    return
  ok, problems = mm.verify()
  if ok:
    res.add(name, "PASS", f"{mm.manifest_path()} — every surface server resolves")
    return
  res.add(name, "FAIL", "; ".join(problems[:4]) + (" …" if len(problems) > 4 else ""),
          "fleet update (rewrites the manifest; hosts deployed before it existed show this "
          "until their next update)")


def _check_hermes_mcp(res, config_text):
  """The Hermes MCP registrations in ~/.hermes/config.yaml (read from the file, never
  the CLI). Fix text names the fleet commands; the hermes integration
  (install-hermes-mcp.sh) is what registers them."""
  # ── MCP servers ──
  # Presence is NOT wiring (2026-10-13, kustos: "No loop-governance MCP tools in catalog"
  # while this check said PASS — it only looked for the NAME). The wiring audit verifies the
  # registered command and argument paths exist, and warns when a command still points into
  # the Hermes venv. Loaded by path, like the loop-gov probe above.
  try:
    import importlib.util as _ilu_mw
    _mw_spec = _ilu_mw.spec_from_file_location(
        "mcp_wiring_for_doctor", FLEET_REPO / "ops" / "scripts" / "manage" / "mcp_wiring.py")
    _mw = _ilu_mw.module_from_spec(_mw_spec)
    _mw_spec.loader.exec_module(_mw)
  except Exception as _mw_err:        # a broken audit must not kill the doctor…
    _mw = None
    # …but it must NOT be silent either: skipping the check quietly is the same failure mode
    # this whole audit exists to remove (a check that cannot run reads as "nothing wrong").
    res.add("MCP wiring audit", "WARN",
        f"unavailable: {type(_mw_err).__name__}: {str(_mw_err)[:120]}",
        "COULD NOT VERIFY the MCP wiring — restore ops/scripts/manage/mcp_wiring.py "
        "(fleet-update.sh deploys it to scripts/mcp_wiring.py)")
  for name, server_script in EXPECTED_MCP_SERVERS.items():
    # Every expected server is expected on every host (cycle 12357).
    if name not in config_text:
      # The fix names the DEPLOYED copy — the path a registration must run (the
      # repo working tree is user-writable and serves whatever that checkout
      # holds; mcp_wiring.audit judges exactly this).
      _fix_args = (_mw.deployed_for(name, server_script) if _mw is not None
                   else f"~/steadfaste-fleet/mcp-servers/{server_script}")
      res.add(f"MCP server ({name})", "FAIL", f"not configured (expected {_fix_args})",
          "Run: fleet install hermes (the hermes integration registers it), then "
          "fleet mcp verify")
      continue

    res.add(f"MCP server ({name})", "PASS", "configured in config.yaml")

    # …but is it WIRED? The paths must still exist or the tools never appear.
    if _mw is not None:
      for _n, _status, _detail, _fix in _mw.audit(config_text, {name: server_script}):
        if _status == "FAIL":
          res.add(f"MCP wiring ({name})", "FAIL", _detail, _fix)
        elif _status == "WARN":
          res.add(f"MCP wiring ({name})", "WARN", _detail, _fix)

    # The interpreter verdict for every expected server now comes from the wiring audit above
    # (fleet venv = PASS, bare command or the Hermes venv = WARN with the fix). The old check
    # here passed ANY command containing "venv" plus "python3" — so it reported the HERMES venv
    # as "uses venv" while the wiring audit warned about the same line: two lines per server that
    # CONTRADICTED each other. The presence line stays (it is informational — "the entry exists");
    # the wiring line is the one that judges the interpreter, so nothing disagrees now.


# The two pinned texts (addendum M3(iii)): Hermes's config names fleet MCP servers but
# the hermes adapter is gated off, so nothing refreshes them.
HERMES_MCP_NO_CLI = ("Hermes MCP registrations present but the hermes CLI is missing: "
                     "run `fleet uninstall hermes`")
HERMES_MCP_OPTED_OUT = ("Hermes MCP registrations present but the hermes integration is "
                        "opted out: run `fleet install hermes` or `fleet uninstall hermes`")


def check_hermes_mcp_integration(res):
  """WARN when ~/.hermes/config.yaml names fleet surface servers while the hermes adapter
  cannot run: no hermes CLI (decided by fleet_cli, the resolver the adapter gate uses — it
  looks beyond PATH), or harness_allowed(hermes) false. The first text wins when both hold."""
  name = "Hermes MCP integration"
  if not CONFIG_FILE.is_file():
    return
  from .mcp_names import _parse_yaml_servers
  from .config import paths_inc
  surface = {"fleet-context", "agent-bus", "tasks", "executor", "loop-governance", "review"}
  present = sorted(set(_parse_yaml_servers(CONFIG_FILE)) & surface)
  if not present:
    return
  inc = paths_inc()
  if inc is None:
    res.add(name, "WARN", "COULD NOT VERIFY — paths.inc.sh not found", "fleet update")
    return
  try:
    cli = subprocess.run(["bash", str(inc), "cli", "hermes"], capture_output=True, text=True,
                         timeout=30, stdin=subprocess.DEVNULL).returncode == 0
    allowed = subprocess.run(["bash", str(inc), "allowed", "hermes"], capture_output=True,
                             text=True, timeout=60, stdin=subprocess.DEVNULL).returncode == 0
  except (OSError, subprocess.TimeoutExpired) as e:
    res.add(name, "WARN", f"COULD NOT VERIFY — {e}", "fleet update")
    return
  if not cli:
    res.add(name, "WARN", HERMES_MCP_NO_CLI, "fleet uninstall hermes")
  elif not allowed:
    res.add(name, "WARN", HERMES_MCP_OPTED_OUT, "fleet install hermes  |  fleet uninstall hermes")
  else:
    res.add(name, "PASS", f"{', '.join(present)} kept current by the hermes integration")
