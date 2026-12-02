#!/usr/bin/env python3
"""Provider/upstream exclusions: ONE policy, projected into each coding agent.

WHY THIS EXISTS (docs/design/agent-interop.md, Luke 2026-10-02: "fix things for
interoperability with different coding agents"): a fix that lives only in one
harness's config file is not a fix, it is that host's private copy. That is
exactly how the Amazon Bedrock exclusion started - hand-written into
~/.hermes/config.yaml, which served ONE harness and taught the fleet nothing, and
which the next agent to hit the same 400 would have had to rediscover.

The three layers, per that doc:

  CONTRACT  config/router-models.json -> provider_exclusions[<provider>]
            {reason, evidence, scope, recorded} (OPTIONAL — the block was
            retired by the 2026-12-02 contract swap: the 2026-11-26 operator
            directive recorded in provider_cleanup_note_2026-11-26 in that
            file already lists bedrock among the allowed, so the allow-list
            below replaces the exclusions) AND provider_inclusions[] (REQUIRED):
            the account's allowed-providers list, mirrored from openrouter.ai
            settings/privacy. The cost guard (orch-model-market-scan.py) prices
            endpoints ONLY from providers on the allow-list, so a missing or
            empty list fails the scan closed. Every exclusion entry MUST carry a
            reason and evidence (the same rule router-pools.py --selftest
            already enforces for effort.excluded), so an exclusion can never be
            an unexplained preference.

  ADAPTER   the HARNESSES table below. Per harness it states HOW to read and
            write THAT harness's own knob. Two rules from the interop doc:
            - the projection goes through the harness's OWN api (`hermes config
              set`), never by editing its config file behind its back, so a
              harness that owns a lifecycle keeps owning it;
            - the harness's own API is VERIFIED before its adapter is written
              (rule 7). `hermes config get provider_routing --json` was probed and
              returns JSON, which is why this adapter can read it without a YAML
              dependency (pyyaml is not installed on the host).

  GAP       a harness with no verified knob is DECLARED here with its reason -
            visible, never silently absent. A gap is reported as a finding when
            that harness is actually present on this host (it can still reach
            the excluded upstream), and as information when it is absent.

  provider-policy.py --check           # drift: each present harness vs the artifact
  provider-policy.py --check --json
  provider-policy.py --write           # apply the artifact via each harness's own api
  provider-policy.py --selftest        # the artifact's own invariants, no host state

Exit codes: 0 = every present harness matches, 1 = drift or gap findings,
3 = could not verify (fail closed - never reported as agreement).

THE ADAPTER INTERFACE (the integration seam)
Every harness is handled by a `ProviderExclusionAdapter` (present/read/write/
describe) selected from the ONE `ADAPTERS` dispatch table by its declared
`mechanism`. `check()`, `--write` and `--selftest` all go through it, so there is
exactly one code path that decides whether a harness is enforced, declared as a
gap, or unverifiable. Adding a projection style (config-file, mcp) is a subclass
plus a dispatch-table entry — not a new branch anywhere else — and an unknown
mechanism FAILS CLOSED to a declared gap. A harness with no verified knob is a
`DeclaredGap`, a first-class adapter, so it is always REPORTED rather than folded
into silence.

Tests: `tests/test_provider_policy_adapters.py` (18 tests, pytest or standalone)
drives the seam with the subprocess call monkeypatched, so it needs no live
harness binary.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

RC_OK = 0
RC_FINDINGS = 1
RC_COULD_NOT_VERIFY = 3

REPO_ROOT = Path(__file__).resolve().parents[3]   # ops/scripts/manage/ -> repo root

# The provider-exclusion surface of each coding agent.
#   mechanism: "config-cli" -> read/write through the harness's own CLI (the
#              interop doc's CLI adapter: "anything that shells out")
#              None -> no verified knob; the entry MUST state why (a gap).
#   presence:  the harness's own artifact on THIS host, the same signal the
#              doctor and ops/install/harnesses/registry.yaml use.
HARNESSES = {
    "hermes": {
        "presence": "~/.hermes/config.yaml",
        "bin": "hermes",
        "surface": "provider_routing.ignore (config.yaml)",
        "mechanism": "config-cli",
        "get": ["config", "get", "provider_routing", "--json"],
        "set": ["config", "set", "provider_routing.ignore"],
        "why": ("Hermes reads provider_routing.ignore out of config.yaml. `hermes "
                "config set` is the harness's own writer, so the projection goes "
                "through its API instead of a YAML edit; `hermes config get "
                "provider_routing --json` is the verified read half."),
    },
    "claude-code": {
        "presence": "~/.claude.json",
        "surface": None,
        "mechanism": None,
        "probed": ("2026-11-24: ~/.claude.json carries NO provider/routing surface — its top-level "
                   "keys are onboarding/telemetry (hasCompletedOnboarding, numStartups, "
                   "firstStartVersion, tipsHistory, …) plus `mcpServers` and `projects`. A "
                   "provider-exclusion knob does not exist in the artifact this policy would "
                   "have to write."),
        "why": ("No provider-exclusion knob, VERIFIED not assumed (probed 2026-11-24): "
                "~/.claude.json has no provider/routing keys at all — only onboarding/telemetry, "
                "`mcpServers` and `projects`. Declared, not guessed: on a host where Claude Code "
                "is present this is a real coverage gap for this policy. Reopen this entry only "
                "with a fresh probe of the harness's OWN api (interop rule 7), never from a doc."),
    },
    "codex": {
        "presence": "~/.codex/config.toml",
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified. ~/.codex/config.toml is "
                "documented in the harness registry for MCP servers only; its "
                "routing surface is unprobed. Declared gap."),
    },
    "pi": {
        "presence": "~/.pi/agent",
        "surface": None,
        "mechanism": None,
        "probed": ("2026-11-24: Pi DOES have a provider surface but NOT an exclusion one. "
                   "~/.pi/agent/settings.json carries `defaultProvider` (openrouter) and "
                   "`defaultModel`; ~/.pi/agent/models-store.json is provider-keyed "
                   "(openrouter, typesafe). Its only config writer is an INTERACTIVE TUI — "
                   "`pi config` opens 'resource configuration' and has no non-interactive "
                   "write form — and `--provider` / `--models` are per-invocation flags. There "
                   "is no denylist/ignore list anywhere, so nothing maps onto "
                   "provider_routing.ignore."),
        "why": ("Provider surface present, exclusion knob absent — VERIFIED not assumed (probed "
                "2026-11-24): settings.json has defaultProvider/defaultModel and "
                "models-store.json is provider-keyed, but the only writer is the interactive "
                "`pi config` TUI and there is no ignore/denylist. Removing a provider from "
                "models-store.json is NOT equivalent to excluding it (openrouter is Pi's "
                "default). Declared gap."),
    },
    "steadfaste-tui": {
        "presence": None,
        "surface": None,
        "mechanism": None,
        "why": ("Harness surface undeclared: ops/install/harnesses/registry.yaml "
                "carries this harness as layer `none` / status `blocked`, so there "
                "is nothing to wire against yet."),
    },
    # Declared with the operator's required agent set (2026-11-23). These four
    # carry NO provider-exclusion mechanism: the registry declares their MCP
    # wiring as `planned`, and no provider-exclusion knob has been probed for
    # any of them. On a host where one IS installed this is a real coverage gap
    # for this policy (reported, never folded into silence) — see
    # test_a_present_harness_with_no_knob_is_a_finding_not_silence.
    "copilot": {
        "presence": "~/.copilot/mcp-config.json",
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified. Copilot CLI's MCP config path "
                "is documented; its provider/routing surface has not been probed on "
                "any host. Declared gap."),
    },
    "cursor": {
        "presence": "~/.cursor/mcp.json",
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified. Cursor reads MCP servers from "
                "mcp.json; nothing about model/provider routing has been probed. "
                "Declared gap."),
    },
    "opencode": {
        "presence": "~/.config/opencode/opencode.json",
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified. OpenCode's own config carries "
                "providers and MCP servers, but the exclusion surface has not been "
                "probed on a host. Declared gap."),
    },
    "docker-agent": {
        "presence": None,
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified, and no config artifact is "
                "declared either (the registry declares this harness by its binary, "
                "`cagent`). Declared gap."),
    },
    "kilo": {
        "presence": "~/.config/kilo/",
        "surface": None,
        "mechanism": None,
        "why": ("No provider-exclusion knob verified. Kilo (a fork of OpenCode) reads "
                "provider/model and MCP servers from ~/.config/kilo/kilo.json, but its "
                "provider-exclusion surface has not been probed on a host. Declared gap."),
    },
}


def default_list() -> Path:
    """The policy artifact, from the repo checkout or the deployed copy."""
    for candidate in (REPO_ROOT / "config" / "router-models.json",
                      Path.home() / ".steadfaste-fleet" / "config" / "router-models.json"):
        if candidate.is_file():
            return candidate
    return REPO_ROOT / "config" / "router-models.json"


def excluded_providers(doc: dict) -> list:
    """The providers the artifact excludes, sorted (the projection's target value)."""
    block = doc.get("provider_exclusions")
    return sorted(block) if isinstance(block, dict) else []

def provider_inclusions(doc: dict) -> list:
    """The providers the artifact includes (the cost guard's pricing basis)."""
    inc = doc.get("provider_inclusions")
    return inc if isinstance(inc, list) else []


def _run(argv, timeout=30):
    """Run a harness's own CLI. Returns (stdout, error-or-None); never raises."""
    exe = shutil.which(argv[0])
    if exe is None:
        return None, f"{argv[0]} is not on PATH"
    try:
        proc = subprocess.run([exe] + list(argv[1:]), capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{argv[0]} failed to run: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, (f"{' '.join(argv)} exited {proc.returncode}"
                      + (f": {detail[-1]}" if detail else ""))
    return proc.stdout, None


class ProviderExclusionAdapter:
    """THE INTEGRATION SEAM — one interface every harness adapter implements.

    This is what "ready for true integration" means concretely: a new harness is a
    SUBCLASS plus one registry entry, never a new branch in `check()`. The seam has
    four operations and nothing else, so a real integration (an MCP surface, a
    plugin, a remote agent) can implement it without knowing how `check()` works.

      present()  -> bool                 is this harness installed on THIS host?
      read()     -> (value|None, err|None)   the harness's live exclusions
      write(v)   -> err|None             project the policy through its OWN api
      describe() -> str                  what/where the knob is (for the doctor)

    Two invariants, both load-bearing:
      * an error is NEVER agreement — `read()` returns an error and the caller
        turns it into exit 3 (could-not-verify), never into a pass;
      * the projection goes through the harness's OWN api, never a config-file
        edit behind its back (interop doc rule: a harness that owns a lifecycle
        keeps owning it).
    """

    kind = "adapter"

    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec

    # -- required by the interface -------------------------------------------
    def present(self) -> bool:
        path = self.spec.get("presence")
        return bool(path) and Path(path).expanduser().exists()

    def read(self):
        raise NotImplementedError

    def write(self, providers: list):
        raise NotImplementedError

    def describe(self) -> str:
        return str(self.spec.get("surface") or self.spec.get("why") or "undeclared")


class ConfigCliAdapter(ProviderExclusionAdapter):
    """A harness whose exclusions live behind its OWN command-line interface.

    `bin` is per-harness DATA, not a literal: the projection must shell out to the
    harness it is projecting onto. (An earlier version hardcoded "hermes" here, so
    a second harness with a real knob would have silently written to the WRONG
    harness — the de-naming failure rule 17 is about.)
    """

    kind = "config-cli"

    def _bin(self) -> str:
        return str(self.spec.get("bin") or self.name)

    def read(self):
        argv = [self._bin()] + list(self.spec["get"])
        out, err = _run(argv)
        if out is None:
            return None, err
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            return None, f"{' '.join(argv)} did not return JSON (got {out.strip()[:120]!r})"
        if not isinstance(parsed, dict):
            return None, f"{' '.join(argv)} returned {type(parsed).__name__}, expected an object"
        ignore = parsed.get("ignore")
        return (sorted(ignore) if isinstance(ignore, list) else []), None

    def write(self, providers: list):
        argv = [self._bin()] + list(self.spec["set"]) + [json.dumps(providers)]
        out, err = _run(argv)
        return err if out is None else None


class DeclaredGap(ProviderExclusionAdapter):
    """A harness with NO verified exclusion knob.

    A gap is a FIRST-CLASS adapter, not a missing branch: it still answers
    `present()` and `describe()`, so the policy reports it as a finding when the
    harness is installed (it can still reach an excluded upstream) instead of
    folding it into silence. Declaring a gap is honest; guessing a knob is not
    (interop rule 7: never infer an API from a doc).
    """

    kind = "gap"

    def read(self):
        return None, "no verified provider-exclusion knob"

    def write(self, providers: list):
        return (f"{self.name}: no verified provider-exclusion knob — the policy is "
                f"NOT enforced for it; {self.spec.get('why', '')}".strip())


# THE ONE DISPATCH TABLE — mechanism -> adapter class. Adding a projection style
# (e.g. "config-file", "mcp") is a data change here plus one subclass; `check()`,
# `--write` and the doctor row all pick it up without modification.
ADAPTERS = {
    "config-cli": ConfigCliAdapter,
    None: DeclaredGap,
}


def adapter_for(name: str, spec: dict) -> ProviderExclusionAdapter:
    """Build the adapter for one harness. Unknown mechanism fails CLOSED."""
    cls = ADAPTERS.get(spec.get("mechanism"))
    if cls is None:
        return DeclaredGap(name, spec)   # fail closed: unenforced is a gap, never a pass
    return cls(name, spec)


def read_live(spec: dict):
    """The harness's live value for this policy, via its own API.

    Returns (value-or-None, error-or-None). An error is NEVER agreement: the
    caller turns it into exit 3.
    """
    return ConfigCliAdapter("hermes", spec).read()


def write_live(spec: dict, providers: list):
    """Apply the artifact through the harness's own API (no file editing)."""
    return ConfigCliAdapter("hermes", spec).write(providers)


def check(doc: dict, only_present: bool = True) -> list:
    """Findings where a present harness disagrees with the artifact, or cannot be told."""
    want = excluded_providers(doc)
    findings = []
    for name, spec in HARNESSES.items():
        adapter = adapter_for(name, spec)
        present = adapter.present()
        if only_present and not present:
            if adapter.kind == "gap":
                findings.append({"harness": name, "kind": "gap-absent",
                                 "detail": f"no projection mechanism declared — {spec['why']}"})
            continue
        if adapter.kind == "gap":
            findings.append({"harness": name, "kind": "gap-present",
                             "detail": (f"this harness is installed on this host but has no "
                                        f"verified provider-exclusion knob, so the policy is "
                                        f"NOT enforced for it — {spec['why']}")})
            continue
        got, err = adapter.read()
        if err is not None:
            findings.append({"harness": name, "kind": "could-not-verify", "detail": err})
            continue
        if got != want:
            findings.append({"harness": name, "kind": "drift",
                             "detail": (f"live {spec['surface']} = {got}, artifact says "
                                        f"{want} (run --write)")})
    return findings


def _selftest(doc: dict) -> int:
    """The artifact's own invariants — no host state read, re-runnable anywhere."""
    failures = []
    block = doc.get("provider_exclusions")
    if block is None:
        print("provider_exclusions : none (nothing excluded)")
    elif not isinstance(block, dict) or not block:
        failures.append(f"provider_exclusions must be a non-empty object: {block!r}")
    else:
        for provider, entry in block.items():
            if not isinstance(entry, dict):
                failures.append(f"provider_exclusions[{provider}] must be an object: {entry!r}")
                continue
            for field in ("reason", "evidence", "scope"):
                if not entry.get(field):
                    failures.append(f"provider_exclusions[{provider}] must carry {field}")
    # provider_inclusions is now the REQUIRED half of the contract: the cost
    # guard (orch-model-market-scan.py) prices endpoints ONLY from providers on
    # this list, so a missing/empty/ill-typed list makes the scan fail closed.
    inc = doc.get("provider_inclusions")
    if not isinstance(inc, list) or not inc:
        failures.append("provider_inclusions must be a non-empty array of provider names "
                        "(the account's allowed-providers list — mirror openrouter.ai "
                        "settings/privacy)")
    else:
        for provider in inc:
            if not isinstance(provider, str) or not provider.strip():
                failures.append(f"provider_inclusions entry must be a non-empty string: {provider!r}")
    adapters = {name: adapter_for(name, spec) for name, spec in HARNESSES.items()}
    for name, adapter in adapters.items():
        if adapter.kind == "gap" and not adapter.spec.get("why"):
            failures.append(f"HARNESSES[{name}] declares no mechanism and no reason")
    if failures:
        print(f"SELFTEST FAILED ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return RC_FINDINGS
    # All checks above append to `failures`; the FAILED branch returns, so
    # reaching here means failures is provably empty — the PASSED message
    # below cannot contradict a finding.
    implemented = sum(1 for a in adapters.values() if a.kind != "gap")
    gaps = sum(1 for a in adapters.values() if a.kind == "gap")
    n_inc = len(inc) if isinstance(inc, list) else 0
    n_exc = len(block) if isinstance(block, dict) else 0
    print(f"SELFTEST PASSED — {n_exc} excluded provider(s), each with reason, evidence "
          f"and scope; {n_inc} included provider(s) (provider_inclusions); "
          f"{implemented} projection mechanism(s) implemented, "
          f"{gaps} harness(es) declared as gaps with a reason")
    return RC_OK


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--list", default=str(default_list()), help="the policy artifact")
    ap.add_argument("--check", action="store_true",
                    help="the default mode: report drift between each present harness and "
                         "the artifact (named explicitly so the documented invocation works)")
    ap.add_argument("--write", action="store_true",
                    help="apply the artifact through each present harness's own API")
    ap.add_argument("--selftest", action="store_true",
                    help="assert the artifact's invariants and exit (no host state read)")
    ap.add_argument("--all-harnesses", action="store_true",
                    help="also report declared gaps for harnesses absent from this host")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    list_path = Path(args.list).expanduser()
    try:
        doc = json.loads(list_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"COULD NOT VERIFY: cannot read {list_path}: {exc}", file=sys.stderr)
        return RC_COULD_NOT_VERIFY

    if args.selftest:
        return _selftest(doc)

    want = excluded_providers(doc)
    if args.write:
        applied, failed = [], []
        for name, spec in HARNESSES.items():
            # route through the SAME interface check() uses — reaching into
            # spec["mechanism"] here would be a second, silently divergent path
            adapter = adapter_for(name, spec)
            if adapter.kind == "gap" or not adapter.present():
                continue
            err = adapter.write(want)
            (failed if err else applied).append(f"{name}: {err}" if err else name)
        for name in applied:
            print(f"wrote {name} {HARNESSES[name]['surface']} = {want}")
        if failed:
            for line in failed:
                print(f"WARNING: {line}", file=sys.stderr)
            return RC_COULD_NOT_VERIFY
        return RC_OK

    findings = check(doc, only_present=not args.all_harnesses)
    if args.json:
        print(json.dumps({"artifact": str(list_path), "excluded": want,
                          "findings": findings}, indent=2))
    else:
        print(f"provider exclusions : {list_path}")
        print(f"excluded            : {', '.join(want) if want else '(none)'}")
        hard = [f for f in findings if f["kind"] != "gap-absent"]
        if not findings:
            print("\nno findings — every present harness matches the artifact")
        else:
            print(f"\n{len(findings)} finding(s) ({len(hard)} requiring attention):")
            for f in findings:
                print(f"  [{f['kind']}] {f['harness']}: {f['detail']}")
    if any(f["kind"] == "could-not-verify" for f in findings):
        return RC_COULD_NOT_VERIFY
    return RC_FINDINGS if any(f["kind"] != "gap-absent" for f in findings) else RC_OK


if __name__ == "__main__":
    sys.exit(main())
