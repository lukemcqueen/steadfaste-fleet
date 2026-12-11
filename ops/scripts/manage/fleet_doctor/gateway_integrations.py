#!/usr/bin/env python3
"""Doctor check: can every gateway integration on this host actually answer?

One result per live config (gateway-<agent>.yaml; the old gateway.yaml is a FAIL). It asks the
things that already decide whether a bot works, rather than re-deciding them:

  * the daemon's own backend builder (a config it rejects never starts);
  * install-gateway-agent.sh <agent> --check (token set and not shared,
    state_namespace, the adapter's `doctor` — i.e. the CLI runs);
  * config_repair.py (a repair is due).

and adds what none of them covers: unfilled <placeholders>, programs and scripts
that do not exist, env names the daemon requires, and whether the job is running.

Severity: FAIL only when a job this host has loaded is broken. A bot that is not
installed (or was unloaded on purpose) is a WARN, so a half-set-up integration
never blocks a push. Nothing here starts a bot, and no token is ever printed.

A leaf module (like stale_premigration_home.py): no relative imports; needs only
the Results `.add` interface. Tested by tests/test_doctor_gateway_integrations.py.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

PREFIX = "Gateway integration"
# What daemon.build_gateway refuses to start without (besides the bot token).
REQUIRED_ENV = ("TELEGRAM_ALLOWED_USERS", "TELEGRAM_HOME_CHANNEL", "GATEWAY_SECRET")
LABEL_PREFIXES = ("com.fleet.", "com.hermes.")      # current, then old name
PLACEHOLDER = re.compile(r"<[A-Za-z][\w -]*>")
_BUILD = ("import json,sys\n"
          "from fleet_gateway.agents import build_backends\n"
          "c=json.load(open(sys.argv[1], encoding='utf-8'))\n"
          "build_backends(c.get('backends') or [], {'bus_url':'','bus_headers':{},'secret':'x'})\n")


def deploy_home() -> Path:
    return Path(os.environ.get("FLEET_DEPLOY_HOME") or Path.home() / ".steadfaste-fleet")


def env_file() -> Path:
    return Path(os.environ.get("FLEET_ENV_FILE") or Path.home() / "steadfaste-fleet" / ".env")


OLD_CONFIG = "gateway.yaml"  # old name
_OLD_JOB = "fleet-gateway"


def load_repair(deploy: Path):
    """config_repair.py as deployed, else the repo copy beside this module."""
    for path in (deploy / "scripts" / "fleet_gateway" / "config_repair.py",
                 Path(__file__).resolve().parents[2] / "fleet_gateway" / "config_repair.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("gw_config_repair", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def env_names(path: Path) -> set:
    """Names with a non-empty value in an env file. Values are not returned."""
    names = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            name, sep, value = line.partition("=")
            if sep and not line.startswith("#") and value.strip().strip("\"'"):
                names.add(name.strip())
    except OSError:
        pass
    return names


def agent_of(path: Path, cfg: dict) -> str:
    if path.name.startswith("gateway-"):
        return path.stem[len("gateway-"):]
    for b in cfg.get("backends") or []:
        if isinstance(b, dict) and b.get("kind") == "command" and b.get("name"):
            return str(b["name"])
    return ""


def job_names(path: Path) -> list:
    """Names this config's job can have, current first. launchd names carry no
    prefix here; the old generic ones are still looked for until moved."""
    if path.name == OLD_CONFIG:
        return [_OLD_JOB]
    agent = path.stem[len("gateway-"):]
    return [f"gateway-{agent}", f"fleet-gateway-{agent}"]


def _run(argv, timeout=90, **kw):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kw)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def job_state(names: list) -> tuple:
    """(state, job id). state: running | down | off | unknown (no job runner)."""
    # macOS (darwin) has launchd, Linux has systemd; detect the runner, as the
    # installer does, so tests can drive either with a stub.
    if shutil.which("launchctl"):
        for name in names:
            for prefix in LABEL_PREFIXES:
                rc, out = _run(["launchctl", "list", prefix + name], timeout=15)
                if rc == 0:
                    return ("running" if '"PID"' in out else "down"), prefix + name
        return "off", LABEL_PREFIXES[0] + names[0]
    # systemd units are fleet-gateway-<agent>; the old generic one has no suffix
    name = _OLD_JOB if names == [_OLD_JOB] else names[-1]
    unit = name + ".service"
    if shutil.which("systemctl"):
        if _run(["systemctl", "--user", "is-active", "--quiet", unit], timeout=15)[0] == 0:
            return "running", unit
        enabled = _run(["systemctl", "--user", "is-enabled", "--quiet", unit], timeout=15)[0] == 0
        return ("down" if enabled else "off"), unit
    return "unknown", name


def _argvs(backend: dict):
    for key in ("command", "usage_command"):
        if isinstance(backend.get(key), list):
            yield key, backend[key]
    for name, spec in (backend.get("commands") or {}).items():
        argv = spec.get("argv") if isinstance(spec, dict) else spec
        if isinstance(argv, list):
            yield f"commands.{name}", argv


def path_problems(cfg: dict) -> list:
    out = []
    for b in cfg.get("backends") or []:
        if not isinstance(b, dict) or b.get("kind") != "command":
            continue
        for where, argv in _argvs(b):
            args = [str(a) for a in argv]
            if any(PLACEHOLDER.search(a) for a in args):
                out.append(f"{where} still holds a <placeholder>")
                continue
            if not args:
                continue
            if not (os.path.isabs(args[0]) and os.access(args[0], os.X_OK)
                    or not os.path.isabs(args[0]) and shutil.which(args[0])):
                out.append(f"{where}: program {args[0]} does not exist or cannot be run")
            for a in args[1:]:
                if os.path.isabs(a) and a.endswith((".py", ".sh")) and not os.path.isfile(a):
                    out.append(f"{where}: script {a} does not exist")
        repo = str((b.get("env") or {}).get("FLEET_SESSION_REPO") or "")
        if repo and not (Path(repo) / ".git").exists():
            out.append(f"env.FLEET_SESSION_REPO is not a git checkout: {repo} "
                       "(the agent's writes are refused)")
    return list(dict.fromkeys(out))


def inspect(path: Path, deploy: Path, env_path: Path, repair=None) -> tuple:
    """(agent, problems, notes) for one live config."""
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        return "", [f"not readable JSON, so the gateway cannot start ({e})"], []
    agent, problems, notes = agent_of(path, cfg), [], []
    if not cfg.get("bots"):
        problems.append("no bots configured")
    problems += path_problems(cfg)
    have = env_names(env_path)
    missing = [n for n in REQUIRED_ENV
               if n not in have and not (n == "GATEWAY_SECRET" and cfg.get("secret"))]
    if missing:
        problems.append(f"not set in {env_path}: {', '.join(missing)}")
    scripts = deploy / "scripts"
    if (scripts / "fleet_gateway" / "agents.py").is_file():
        python = deploy / "venv" / "bin" / "python3"
        rc, out = _run([str(python) if python.exists() else sys.executable, "-c", _BUILD,
                        str(path)], timeout=30, cwd=str(scripts),
                       env={**os.environ, "PYTHONPATH": str(scripts)})
        if rc != 0:
            problems.append("the daemon rejects this config: "
                            + (out.strip().splitlines() or ["?"])[-1][:300])
    installer = scripts / "install-gateway-agent.sh"
    if agent and installer.is_file():
        rc, out = _run(["bash", str(installer), agent, "--check"], timeout=120,
                       env={**os.environ, "FLEET_DEPLOY_HOME": str(deploy),
                            "FLEET_ENV_FILE": str(env_path)})
        if rc != 0:
            bad = [x.lstrip("✗ ").strip() for x in out.splitlines() if x.startswith("✗")]
            problems.append("; ".join(bad or out.strip().splitlines()[-1:])[:400])
    if hasattr(repair, "pending"):           # an older deployed copy has no such view
        due = repair.pending(cfg)
        if due:
            notes.append("repair due: " + "; ".join(due))
    return agent, list(dict.fromkeys(problems)), notes


def repair_and_restart(deploy: Path) -> tuple:
    """`--fix`: run the config repair, restart only changed, already-loaded jobs.

    Never starts a bot that is not loaded. Returns (ok, messages).
    """
    repair = load_repair(deploy)
    if repair is None:
        return True, []
    before = {p: p.read_bytes() for p in repair.live_configs(deploy)}
    ok, messages = repair.run(deploy, "apply") == 0, []
    for path, old in before.items():
        if path.read_bytes() == old:
            continue
        state, job = job_state(job_names(path))
        if state not in ("running", "down"):
            continue
        if job.endswith(".service"):
            argv = ["systemctl", "--user", "restart", job]
        else:
            argv = ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{job}"]
        rc, _ = _run(argv, timeout=60)
        ok = ok and rc == 0
        messages.append(f"{'restarted' if rc == 0 else 'COULD NOT restart'} {job}")
    return ok, messages


def check_gateway_integrations(res) -> None:
    deploy, env_path = deploy_home(), env_file()
    repair = load_repair(deploy)
    if repair is None or not deploy.is_dir():
        res.add(f"{PREFIX}s", "PASS", "no gateway deployed on this host")
        return
    configs = repair.live_configs(deploy)
    if not configs:
        res.add(f"{PREFIX}s", "PASS", "no gateway configured on this host")
        return
    for path in configs:
        try:
            agent, problems, notes = inspect(path, deploy, env_path, repair)
            state, job = job_state(job_names(path))
        except Exception as e:  # noqa: BLE001 — one odd config must not stop the doctor
            res.add(f"{PREFIX}: {path.name}", "WARN", f"could not be checked: {e!r}")
            continue
        name = f"{PREFIX}: {path.name}"
        install = f"bash {deploy}/scripts/install-gateway-agent.sh {agent or '<agent>'}"
        repair_cmd = f"python3 {deploy}/scripts/fleet_gateway/config_repair.py --deploy {deploy}"
        fix = ""
        if problems:
            status = "FAIL" if state in ("running", "down") else "WARN"
            fix = (f"{repair_cmd}  # then " if notes else "") + \
                f"fix {path}, verify with: {install} --check"
        elif state == "down":
            status, fix = "FAIL", f"{install}  # see the job's log first"
            problems = [f"{job} is loaded but not running"]
        elif state == "off":
            status, fix = "WARN", f"{install}  # starts the bot"
            problems = [f"configured but not running: {job} is not loaded"]
        elif notes:
            status, fix = "WARN", repair_cmd
        else:
            status = "PASS"
        if path.name == OLD_CONFIG:
            status = "FAIL"
            problems.insert(0, "every gateway is named for its agent; this is the old generic name")
            fix = f"bash {deploy}/scripts/fleet-update.sh --force  # renames it and its job"
        detail = "; ".join(problems + notes) or f"{agent}: config, token, CLI ok; {job} {state}"
        res.add(name, status, detail, fix)
