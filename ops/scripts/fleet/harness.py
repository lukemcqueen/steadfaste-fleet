#!/usr/bin/env python3
"""harness.py — `fleet harness`: wire any coding agent to the fleet context store.

WHY THIS EXISTS: the fleet will consume ONE capability from N heterogeneous
coding agents (Pi, Hermes, Claude Code, Codex, …). That knowledge was already
written down once — `ops/install/harnesses/registry.yaml` — but acting on it
meant a developer hand-copying an extension and hand-typing a tool allowlist.
Hand-typed lists rot: the tool surface grows in `context_tools.TOOLS` and the
`--tools` literal in the registry quietly stops matching, so Pi loses a tool
while everything still looks wired.

This command is a DRIVER over the registry, never a second definition of it:
it reads the registry, executes the declared install operations, and DERIVES
the run line's tool list from the contract — so adding a tool to the contract
changes what `fleet harness install pi` prints with no registry edit.

    fleet harness list                 what is declared, and its layer
    fleet harness show <name>          install / run / verify for one harness
    fleet harness install <name> [--dir DIR]
                                    do the file steps, print the run line
    fleet harness verify [<name>]      registry current? store reachable? artifact there?
    fleet harness add <name> --layer mcp|cli-extension|cli-hook|none --surface '...'
    fleet harness allowed <name>       exit 0 iff present on this host AND not opted out
    fleet harness wiring               JSON: per harness, allowed?, its CLI and register scripts
                                    (what `fleet install` / `fleet uninstall` drive)

Layers (same four the registry declares):
  mcp            harness reads an MCP server from its own config — we print the
                 registration entry and NEVER edit that harness's config file
  cli-extension  no MCP client; install copies the shipped artifact, run line is
                 generated with the full derived `--tools` surface (Pi)
  cli-hook       only needs the lifecycle trigger run at a boundary
  none           declared unsupported, with the reason — visible, not silent

Design: docs/design/agent-interop.md · Runbook: docs/runbooks/context-integration.md
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    # COULD NOT VERIFY (3), never a bare failure (1): the fleet ships a resolver whose
    # whole job is to pick an interpreter that CAN import a module, and it defines 3 so
    # callers never read "cannot check" as a negative result. Exiting 1 here reported
    # every harness as broken on a host that simply could not run the check — measured
    # on this host under the Hermes tools python3, while the same host has a capable
    # interpreter the resolver selects.
    print("fleet harness: COULD NOT VERIFY — no interpreter could import PyYAML, so the "
          "harness registry cannot be read.", file=sys.stderr)
    print("  Run it through the fleet resolver, which selects an interpreter that can:",
          file=sys.stderr)
    print("    bash ops/scripts/lib/python-with-module.sh yaml "
          "ops/scripts/fleet/harness.py <args>", file=sys.stderr)
    sys.exit(3)

HERE = Path(__file__).resolve().parent          # repo: <repo>/ops/scripts/fleet

# The layer vocabulary, in the order the usage text lists it. `fleet harness list`
# prints this so a reader can see every layer the registry trades in — a layer no
# harness currently declares (cli-extension today) is still part of the contract.
LAYERS = ("mcp", "cli-extension", "cli-hook", "none")


def registry_dir() -> Path:
    """Where registry.yaml lives: override, repo layout, or deployed layout.

    The deployed harness.py is FLAT (`~/.steadfaste-fleet/scripts/fleet-harness.py`)
    because `scripts/fleet` is the launcher file — so this must not assume a
    directory shape. Every candidate is checked, and the last one is only a
    fallback for the error message.
    """
    override = os.environ.get("FLEET_HARNESS_DIR")
    candidates = [
        Path(override) if override else None,
        HERE.parents[1] / "install" / "harnesses",                        # repo: ops/install/harnesses
        Path.home() / "steadfaste-fleet" / "ops" / "install" / "harnesses",
        Path.home() / "steadfaste-fleet" / "harnesses",
        Path.home() / ".steadfaste-fleet" / "ops" / "install" / "harnesses",
        Path.home() / ".steadfaste-fleet" / "harnesses",                     # deployed
    ]
    for c in candidates:
        if c and (c / "registry.yaml").is_file():
            return c
    return HERE.parents[1] / "install" / "harnesses"


def contract_tools_py() -> Path | None:
    """The ONE implementation, as a file: repo layout first, then deployed."""
    candidates = [
        Path(os.environ["FLEET_CONTEXT_TOOLS"]) if os.environ.get("FLEET_CONTEXT_TOOLS") else None,
        HERE.parents[1] / "services" / "mycortex-mem" / "context_tools.py",   # repo: ops/services
        Path.home() / "steadfaste-fleet" / "ops" / "services" / "mycortex-mem" / "context_tools.py",
        Path.home() / ".steadfaste-fleet" / "services" / "mycortex-mem" / "context_tools.py",
    ]
    for p in candidates:
        if p and p.is_file():
            return p
    return None


def context_cli() -> Path | None:
    """The shared CLI adapter (fleet-context.py): repo layout first, then deployed."""
    candidates = [
        Path(os.environ["FLEET_CONTEXT_CLI"]) if os.environ.get("FLEET_CONTEXT_CLI") else None,
        HERE.parent / "fleet-context.py",                                    # repo: <repo>/ops/scripts
        Path.home() / "steadfaste-fleet" / "ops" / "scripts" / "fleet-context.py",
        Path.home() / ".steadfaste-fleet" / "scripts" / "fleet-context.py",
    ]
    for p in candidates:
        if p and p.is_file():
            return p
    return None



def load_registry() -> dict:
    reg = registry_dir() / "registry.yaml"
    if not reg.is_file():
        print(f"fleet harness: registry.yaml not found (looked in {registry_dir()})",
              file=sys.stderr)
        sys.exit(1)
    try:
        data = yaml.safe_load(reg.read_text()) or {}
    except yaml.YAMLError as exc:
        print(f"fleet harness: registry is not valid YAML — fix it first.\n  {reg}\n  {exc}",
              file=sys.stderr)
        sys.exit(1)
    if not isinstance(data.get("harnesses"), list) or not data["harnesses"]:
        print("fleet harness: registry declares no harnesses", file=sys.stderr)
        sys.exit(1)
    return data


def find(reg: dict, name: str) -> dict | None:
    return next((h for h in reg["harnesses"] if h.get("name") == name), None)


def contract_tool_names() -> list[str]:
    """The ONE implementation's tool surface — the source the run line derives from."""
    p = contract_tools_py()
    if p is None:
        return []
    spec = importlib.util.spec_from_file_location("hc_harness_context_tools", p)
    if spec is None or spec.loader is None:
        return []
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return [t["name"] for t in mod.TOOLS]


def artifact_tool_names(h: dict) -> list[str]:
    """The tools a cli-extension artifact actually registers.

    The `--tools` allowlist must name tools that EXIST in the harness, so the
    line is the contract INTERSECTED with what the artifact registers — never the
    whole contract (which would advertise a tool Pi cannot call) and never a
    hand-typed literal (which silently rots when the contract grows). The parsing
    is the same shape `tests/test_context_harnesses.py` already pins.
    """
    artifact = h.get("artifact")
    if not artifact:
        return []
    p = registry_dir() / h["name"] / artifact
    if not p.is_file():
        return []
    import re
    return sorted(set(re.findall(r'tool\(\s*"([a-z_]+)"', p.read_text())))


def derived_run_line(h: dict) -> tuple[str, list[str]] | None:
    """(run line, contract tools this harness does NOT expose).

    The LAYER decides where the tool surface comes from, and therefore whether a
    `--tools` allowlist belongs in the run line at all:

    * `mcp` (Pi included): the memory/session contract arrives from the MCP server
      (`~/.pi/agent/mcp.json`), so the run line must NOT carry an allowlist. The
      hand-maintained list this function used to emit was the drift it exists to
      remove — it rotted, and an omitted gate tool made Pi commits fail.
    * `cli-extension`: no MCP client, so the CLI IS the surface and the allowlist
      is derived from the contract ∩ what the artifact actually registers. An
      artifact that registers nothing is unverifiable, so expose the base tools
      only and RETURN the gap instead of silently listing tools that may not exist.
    """
    ext = h.get("artifact")
    layer = h.get("layer")
    if layer == "mcp":
        return (f"pi -e {ext}", []) if ext else None
    base = list(h.get("tools_base") or [])
    if not base:
        return None
    names = contract_tool_names()
    if not names:
        return None
    registered = artifact_tool_names(h)
    if not registered:
        return f"pi -e {ext} --tools {','.join(base)}", list(names)
    exposed = [n for n in names if n in registered]
    unexposed = [n for n in names if n not in registered]
    return f"pi -e {ext} --tools {','.join(base + exposed)}", unexposed


# ── commands ────────────────────────────────────────────────────

def cmd_list(reg: dict, as_json: bool = False) -> int:
    order = {"shipped": 0, "documented": 1, "blocked": 2, "planned": 3}
    hs = sorted(reg["harnesses"], key=lambda h: (order.get(h.get("status", "planned"), 9),
                                                 h["name"]))
    if as_json:
        # Machine-readable view, so a CONSUMER never has to parse the registry itself.
        # The doctor reads the harness list through this command because it may run under
        # an interpreter without PyYAML (fleet-update.sh invokes it as a bare `python3`),
        # and `fleet` already resolves a capable interpreter for the registry. One source,
        # one capability resolution: a consumer that imported yaml here would be a second
        # copy of both.
        import json as _json
        print(_json.dumps({
            "count": len(hs),
            "layers": list(LAYERS),
            "harnesses": [{
                "name": h.get("name"),
                "layer": h.get("layer"),
                "status": h.get("status", "planned"),
                "surface": h.get("surface", ""),
                "presence": h.get("presence") or [],
                "why": " ".join((h.get("why") or "").split())[:200],
                "install": (h.get("install") or "").strip(),
            } for h in hs],
        }, indent=2))
        return 0
    print(f"Declared harnesses: {len(hs)}\n")
    print(f"  {'HARNESS':<16} {'LAYER':<14} {'STATUS':<11} SURFACE")
    for h in hs:
        print(f"  {h['name']:<16} {h['layer']:<14} {h.get('status', 'planned'):<11} "
              f"{h.get('surface', 'n/a')}")
    print(f"\n  layers: {' · '.join(LAYERS)}   (fleet harness add <name> --layer <one>)")
    print("  fleet harness install <name> [--dir DIR]   wire it into a project")
    print("  fleet harness verify  [<name>]             prove it, don't assume it")
    return 0


def cmd_show(reg: dict, name: str) -> int:
    h = find(reg, name)
    if h is None:
        return _unknown(name)
    print(f"{h['name']} — layer `{h['layer']}` · status `{h.get('status', 'planned')}` "
          f"· surface `{h.get('surface', 'n/a')}`\n")
    print(f"Why this layer:\n  {h.get('why', '').strip()}\n")
    if h.get("install"):
        print("Install:\n" + "\n".join(f"  {l}" for l in h["install"].strip().splitlines()) + "\n")
    derived = derived_run_line(h)
    if derived:
        print("Run:\n  " + derived[0] + "\n")
        if derived[1]:
            print("  note: contract tools not exposed by this harness: "
                  + ", ".join(derived[1]) + "\n")
    elif h.get("run"):
        print("Run:\n  " + h["run"].strip() + "\n")
    if h.get("verify"):
        print("Verify:")
        for i, v in enumerate(h["verify"], 1):
            print(f"  {i}. {v}")
    return 0


def cmd_install(reg: dict, name: str, target: Path) -> int:
    h = find(reg, name)
    if h is None:
        return _unknown(name)
    layer = h["layer"]
    print(f"fleet harness install {name}  →  {target}   (layer: {layer})\n")

    if layer == "none":
        print(f"NOT SUPPORTED — {h.get('why', 'no surface declared').strip()}")
        print("The gap is declared on purpose: a guessed wiring exists and does nothing.")
        return 1

    if layer in ("cli-hook",):
        print("This harness needs no tool surface — wire the lifecycle trigger:")
        print(f"  {reg.get('defaults', {}).get('trigger', 'session-autocheckpoint.py')}")
        return 0

    # File steps (cli-extension today; any layer may declare install_ops later)
    ops = h.get("install_ops") or []
    for op in ops:
        if "mkdir" in op:
            (target / op["mkdir"]).mkdir(parents=True, exist_ok=True)
            print(f"  ✓ mkdir {op['mkdir']}")
        elif "copy" in op:
            src = registry_dir() / op["copy"]["from"]
            dst = target / op["copy"]["to"]
            if not src.is_file():
                print(f"  ✗ missing artifact: {src}", file=sys.stderr)
                return 1
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            print(f"  ✓ {op['copy']['to']}  (from {op['copy']['from']})")

    if not ops:
        # No machine-executable steps for this harness: print the declared install
        # prose rather than inventing one. (Layer `mcp`: the config file belongs
        # to the OTHER tool — we hand the developer the entry, never edit it.)
        print("Manual step (this harness owns its own config):")
        print("\n".join(f"  {l}" for l in (h.get("install") or "  (none declared)").strip().splitlines()))

    derived = derived_run_line(h)
    if derived:
        run, unexposed = derived
        if layer == "mcp":
            mcp_server = reg.get("defaults", {}).get("mcp_server", "the harness's MCP config")
            print(f"\nRun (tool surface arrives over MCP — {mcp_server}; no --tools "
                  "allowlist, so nothing can be silently excluded):")
        else:
            print("\nRun (tool list derived from the contract — do not hand-edit):")
        print(f"  {run}")
        if unexposed:
            print(f"  note: this extension does not expose: {', '.join(unexposed)}")
        envs = reg.get("defaults", {}).get("env", [])
        if envs:
            print("\nSession identity (else derived from git, which is usually right):")
            for e in envs:
                val = "pi" if e == "FLEET_SESSION_HARNESS" else "<value>"
                print(f"  export {e}={val}")

    if h.get("verify"):
        print("\nThen prove it (a copied file is not a working wiring):")
        for i, v in enumerate(h["verify"], 1):
            print(f"  {i}. {v}")
    return 0


def declared_artifacts(h: dict) -> list:
    """A harness declares its artifact(s) as ONE string OR a LIST of strings.

    `registry.yaml` uses both shapes — pi declares two extension files — so every
    consumer normalises instead of assuming. Assuming a string produced
    `TypeError: unsupported operand type(s) for /: 'PosixPath' and 'list'` in
    `verify pi`, AFTER the registry and store lines had printed, which made a
    crashed check look like a healthy one.
    """
    a = h.get("artifact")
    if not a:
        return []
    return [a] if isinstance(a, str) else [str(x) for x in a]


def judge_artifacts(h: dict) -> tuple[bool, int, int]:
    """Print one line per declared artifact. Returns (all present, present, total)."""
    files = declared_artifacts(h)
    ok = True
    present = 0
    for rel in files:
        p = registry_dir() / h["name"] / rel
        if p.is_file():
            print(f"artifact: {h['name']}/{rel} present")
            present += 1
        else:
            print(f"artifact: MISSING — {p}")
            ok = False
    return ok, present, len(files)


def deploy_home() -> Path:
    """The deploy dir — the same default paths.inc.sh's fleet_deploy_dir uses."""
    return Path(os.environ.get("FLEET_DEPLOY_HOME") or (Path.home() / ".steadfaste-fleet"))


def probe_presence(p) -> tuple[bool, str]:
    """One `presence:` probe → (holds, label).

    Forms: `cmd:<name>` (string) or `{cmd: <name>}` — the CLI resolves on PATH;
    a path — a leading `~` is the home dir and a leading `$FLEET_DEPLOY_HOME` the
    deploy dir (so a probe follows a relocated deploy dir instead of assuming
    ~/.steadfaste-fleet).
    """
    from shutil import which
    if isinstance(p, dict) and "cmd" in p:
        return which(str(p["cmd"])) is not None, f"cmd:{p['cmd']}"
    if not isinstance(p, str):
        return False, repr(p)
    if p.startswith("cmd:"):
        return which(p[4:].strip()) is not None, p
    if p.startswith("$FLEET_DEPLOY_HOME"):
        path = Path(str(deploy_home()) + p[len("$FLEET_DEPLOY_HOME"):])
    else:
        path = Path(os.path.expanduser(p))
    if path.parent.name == "bin" and path.is_file():
        # A binary probe (…/bin/<cli>) counts only when it is executable — the same
        # rule paths.inc.sh fleet_has_hermes applies (`-x`); a parity test pins it.
        return os.access(path, os.X_OK), p
    return path.is_dir() or path.is_file(), p


def harness_presence_line(h: dict) -> tuple[str, str]:
    """('present'|'absent'|'undeclared', detail) from the registry's own `presence:`.

    A harness is PRESENT when any declared probe holds: a `~/.pi/agent` style path
    exists, or a `cmd:foo` is on PATH. Presence is what makes "unwired" a fault —
    a host without the harness is not one.
    """
    probes = h.get("presence")
    if probes is None:
        return "undeclared", "the registry declares no `presence:` for it"
    if not probes:
        return "absent", "declares an empty presence list"
    hits = [probe_presence(p) for p in probes]
    for ok, label in hits:
        if ok:
            return "present", label
    return "absent", f"none of { [l for _, l in hits] }"


def optout_marker(name: str) -> Path:
    """`fleet uninstall <h>` writes this; `fleet install <h>` clears it."""
    return deploy_home() / "state" / "harness-optout" / name


def harness_allowed(reg: dict, name: str) -> tuple[bool | None, str]:
    """harness_allowed(h) = registry presence matches AND no opt-out marker.

    Returns (True|False, reason), or (None, reason) for a name the registry does
    not declare. The ONE implementation: bash calls `fleet harness allowed <h>`,
    fleet.py imports this.
    """
    h = find(reg, name)
    if h is None:
        return None, f"unknown harness '{name}'"
    marker = optout_marker(name)
    if marker.exists():
        return False, f"opted out ({marker}; `fleet install {name}` clears it)"
    kind, detail = harness_presence_line(h)
    if kind == "present":
        return True, f"present — {detail}"
    return False, f"{kind} — {detail}"


def cmd_allowed(reg: dict, name: str | None) -> int:
    if not name:
        return _unknown("<none>")
    ok, reason = harness_allowed(reg, name)
    if ok is None:
        return _unknown(name)
    print(f"{name}: {'allowed' if ok else 'not allowed'} — {reason}")
    return 0 if ok else 1


def harness_cli_name(h: dict) -> str:
    """The CLI a harness is driven through: its first `cmd:` presence probe, else its name.

    `fleet install` gates wiring on this CLI resolving (fleet_cli); pi declares only a
    path probe, so its CLI is its name.
    """
    for p in h.get("presence") or []:
        if isinstance(p, dict) and "cmd" in p:
            return str(p["cmd"])
        if isinstance(p, str) and p.startswith("cmd:"):
            return p[4:].strip()
    return str(h.get("name"))


def register_scripts(h: dict) -> list:
    """Distinct `register` scripts of a harness's capabilities, in declaration order,
    excluding fleet-update.sh (the deploy is not a per-harness adapter)."""
    out = []
    for cap in (h.get("capabilities") or {}).values():
        if not isinstance(cap, dict):
            continue
        s = cap.get("register")
        if not isinstance(s, str) or not s.strip().startswith("ops/"):
            continue
        s = s.strip()
        if Path(s).name == "fleet-update.sh" or s in out:
            continue
        out.append(s)
    return out


def cmd_wiring(reg: dict) -> int:
    """Machine-readable wiring plan, one entry per declared harness."""
    rows = []
    for h in reg["harnesses"]:
        ok, reason = harness_allowed(reg, h["name"])
        rows.append({"name": h["name"], "allowed": bool(ok), "reason": reason,
                     "cli": harness_cli_name(h), "register": register_scripts(h)})
    print(json.dumps({"harnesses": rows}, indent=2))
    return 0


def adapter_verify(script: Path) -> tuple[str, bool]:
    """Drive the per-harness adapter's OWN `--verify`.

    The per-harness probe lives in the per-harness file: install-hermes-mcp.sh knows
    how to ask Hermes whether the surface is registered; harness.py must not grow a
    second opinion per harness. An adapter with no --verify is "could not verify",
    never a pass.
    """
    # A missing adapter is "could not verify", not "not wired": bash exits 127 on a
    # path that does not exist rather than raising, which would otherwise render as
    # a confident NOT WIRED for a file nobody ever wrote.
    if not script.is_file():
        return f"COULD NOT VERIFY — no adapter at {script}", False
    try:
        r = subprocess.run(["bash", str(script), "--verify"],
                           capture_output=True, text=True, timeout=180)
    except Exception as e:
        return f"COULD NOT VERIFY — {type(e).__name__}: {e}", False
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    tail = out.splitlines()[-1] if out else f"exit {r.returncode}"
    if r.returncode == 0:
        return f"registered — {tail}", True
    return f"NOT WIRED — {tail}", False


def cmd_verify(reg: dict, name: str | None) -> int:
    ok = True
    declared_gap = False

    # 1. Registry + generated docs current
    gen = registry_dir() / "generate-harnesses.py"
    if gen.is_file():
        r = subprocess.run([sys.executable, str(gen), "--check"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            print(f"registry: current — {(r.stdout or '').strip()}")
        else:
            print(f"registry: STALE — {(r.stderr or r.stdout).strip()}")
            ok = False
    else:
        print(f"registry: generator not found at {gen} — cannot check derived docs")
        ok = False

    # 2. Store reachable through the shared CLI
    cli = context_cli()
    if cli is not None:
        r = subprocess.run([sys.executable, str(cli), "mem_context", "{}"],
                           capture_output=True, text=True, timeout=90)
        out = (r.stdout or "") + (r.stderr or "")
        if "memory unavailable" in out:
            print("store: UNREACHABLE — memory unavailable through the CLI")
            ok = False
        elif '"card"' in out or '"error"' in out:
            print("store: reachable")
        else:
            print(f"store: unexpected response — {out.strip()[:200]}")
            ok = False
    else:
        print(f"store: CLI not found at {cli} — cannot check")
        ok = False

    # 3. Artifacts. With a name: that harness's. Without one: EVERY harness that
    #    declares artifacts — the bare "result: PASS" this form used to print judged
    #    no artifact at all, so a host whose harness files had been deleted was told
    #    PASS. A partial check that reports a bare PASS is the false green this whole
    #    command exists to prevent.
    if name:
        h = find(reg, name)
        if h is None:
            return _unknown(name)
        _aok, _present, _total = judge_artifacts(h)
        ok = ok and _aok
        if _total == 0:
            print(f"artifact: {name} declares none — nothing to check")
        # 4. WIRING — what "artifact present" can never answer: is the coding agent
        #    here at all, is its adapter installed, and is the surface really
        #    registered? A declared gap is REPORTED, never passed as a green.
        layer = (h.get("layer") or "").strip()
        status = (h.get("status") or "").strip()
        if layer == "none" or status == "blocked":
            why = (((h.get("why") or "declared unsupported").strip().splitlines()) or [""])[0]
            print(f"wiring:  DECLARED GAP ({status or layer}) — {why}")
            declared_gap = True
        else:
            declared_gap = False
            kind, detail = harness_presence_line(h)
            if kind == "absent":
                print(f"agent:   absent — {detail}")
                print("         a host without the harness is not a fault")
            elif kind == "undeclared":
                print(f"agent:   COULD NOT VERIFY — {detail}")
                ok = False
            else:
                print(f"agent:   present — {detail}")
                repo_root = registry_dir().parents[2]
                caps = h.get("capabilities") or {}
                for cap in ("context", "skills", "governance"):
                    c = caps.get(cap) or {}
                    script = c.get("register")
                    label = f"{cap}:".ljust(12)
                    if not script:
                        print(f"{label}no adapter declared in the registry")
                        ok = False
                        continue
                    sp = Path(str(script))
                    if not sp.is_absolute():
                        sp = repo_root / str(script)
                    if not sp.is_file():
                        sp = Path.home() / ".steadfaste-fleet" / "scripts" / Path(str(script)).name
                    if not sp.is_file():
                        print(f"{label}adapter MISSING — {script}")
                        ok = False
                        continue
                    if cap == "context":
                        msg, good = adapter_verify(sp)
                        print(f"{label}{msg}")
                        ok = ok and good
                    else:
                        print(f"{label}adapter present — {script}")
        run = derived_run_line(h) if h.get("layer") == "cli-extension" else None
        if run and not contract_tool_names():
            print("contract: tool surface not loadable — run line cannot be derived")
            ok = False
        print(f"next: fleet harness install {name} --dir <your-project>")
    else:
        present = judged = 0
        for h in reg["harnesses"]:
            _aok, _present, _total = judge_artifacts(h)
            ok = ok and _aok
            present += _present
            judged += _total
        if judged == 0:
            print("artifacts: no harness declares one — nothing to check")
        else:
            print(f"artifacts: {present}/{judged} present")

    if name and declared_gap:
        print("\nresult: " + ("PASS (declared gap — nothing to wire)" if ok else "FAIL"))
    else:
        print("\nresult: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def cmd_add(reg: dict, name: str, layer: str, surface: str) -> int:
    gen = registry_dir() / "generate-harnesses.py"
    if not gen.is_file():
        print(f"fleet harness: generator not found at {gen}", file=sys.stderr)
        return 1
    r = subprocess.run([sys.executable, str(gen), "--add", name,
                        "--layer", layer, "--surface", surface],
                       capture_output=True, text=True, timeout=60)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    if r.returncode != 0:
        return r.returncode
    print("\nNEXT (required — a scaffolded entry is not a wired harness):")
    print(f"  1. fill why / install / verify in {registry_dir() / 'registry.yaml'}")
    print(f"  2. {gen} && {gen} --check")
    print(f"  3. fleet harness install {name} --dir <your-project>")
    return 0


def _unknown(name: str) -> int:
    print(f"fleet harness: unknown harness '{name}' — try: fleet harness list", file=sys.stderr)
    return 2


# ── entrypoint ──────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fleet harness",
                                 description="Wire a coding agent to the fleet context store.")
    ap.add_argument("cmd", nargs="?", default="list",
                    choices=["list", "show", "install", "verify", "add", "allowed", "wiring",
                             "help"])
    ap.add_argument("name", nargs="?")
    ap.add_argument("--dir", default=".", help="target project dir (install)")
    ap.add_argument("--layer", default="mcp")
    ap.add_argument("--surface", default="")
    ap.add_argument("--json", action="store_true",
                    help="machine-readable output (list): name/layer/status/presence")
    a = ap.parse_args(argv)

    if a.cmd == "help":
        print((__doc__ or "").strip())
        return 0

    reg = load_registry()
    if a.cmd == "list":
        return cmd_list(reg, as_json=a.json)
    if a.cmd == "show":
        return cmd_show(reg, a.name) if a.name else _unknown("<none>")
    if a.cmd == "install":
        return cmd_install(reg, a.name, Path(a.dir).expanduser().resolve()) if a.name else _unknown("<none>")
    if a.cmd == "verify":
        return cmd_verify(reg, a.name)
    if a.cmd == "allowed":
        return cmd_allowed(reg, a.name)
    if a.cmd == "wiring":
        return cmd_wiring(reg)
    if a.cmd == "add":
        return cmd_add(reg, a.name, a.layer, a.surface) if a.name else _unknown("<none>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
