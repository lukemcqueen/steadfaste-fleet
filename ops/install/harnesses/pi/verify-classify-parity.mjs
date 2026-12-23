#!/usr/bin/env node
/**
 * verify-classify-parity.mjs — pi's write gate must follow the shared command contract.
 *
 * Drives every corpus command through BOTH the real extension (over the repo's
 * ops/scripts/lib/write-gate.py) and the real contract CLI (`loop-gov-classify.py`), and requires
 * the SAME verdict. One divergent case fails the run.
 *
 *   node ops/install/harnesses/pi/verify-classify-parity.mjs
 *
 *   rc 0 = every case agrees (pi follows the contract)
 *   rc 1 = a case diverged, printed with both verdicts
 *   rc 3 = COULD NOT VERIFY (no jiti loader / no contract CLI) — not a pass
 *
 * The LOCK predicate is a stub that always refuses, so "allowed" can only come from the
 * classification (a read or a sanctioned lane).
 *
 * PI_GOV_EXT points the driver at another copy of the extension: tests/test_pi_governance_gate.py
 * uses a revision with its own command table to prove that a divergence FAILS here.
 */
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const require = createRequire(import.meta.url);
const HERE = path.dirname(fileURLToPath(import.meta.url));
const EXT = process.env.PI_GOV_EXT ?? path.join(HERE, "extensions", "fleet-governance.ts");
const REPO = path.resolve(HERE, "../../../..");   // ops/install/harnesses/pi → repo root
const PY = process.env.FLEET_GOVERNANCE_PYTHON ?? "python3";

// ── the corpus: every disagreement class we have actually seen, plus edges ──
const CORPUS = [
  // reads (lock-free)
  "ls -la", "cat README.md", "grep -n foo file.py", "pwd", "ps aux",
  "git status --short", "git log --oneline -5", "git diff HEAD",
  "git -C /tmp/x status", "git --no-pager log --oneline -3",
  "git ls-remote origin main", "git ls-remote --exit-code origin main",
  "git ls-remote origin main | head -3",
  "git blame README.md", "git shortlog -5", "git whatchanged -1", "git grep -n foo",
  "git reflog", "git reflog show", "git show-ref --heads",
  "docker ps", "docker logs web", "systemctl status x", "journalctl -u x | tail -5",
  "curl -sI https://example.com", "pip list",
  // writes (need the lock)
  "cp a b", "mv a b", "rm -rf /tmp/x", "mkdir /tmp/d", "touch f", "tee out",
  "install a b", "find . -exec rm {} +", "sort -o out f", "date -s 2026-01-01",
  "journalctl --vacuum-time=1d", "env bash -c x", "sh -c echo", "hostname newname",
  "git commit -m x", "git push", "git checkout main", "git branch -d x", "git tag v1",
  "git fetch origin main", "git reflog delete HEAD@{1}",
  "git reflog expire --expire=now --all", "git -C /tmp/x commit -m x",
  "docker run -d app", "docker exec -it app sh", "docker compose up -d",
  "systemctl restart app", "pip install foo", "curl -s https://example.com/api -d d=1",
  "python3 script.py", "python3 -c 'print(1)'",
  "cat f > out", "echo hi > f", "ls && rm x", "ls | sh",
  // sanctioned lanes the Hermes side already honours (the adapter must follow)
  "rm -f /tmp/x /tmp/y && echo cleaned",
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
  "~/steadfaste-fleet/ops/scripts/fleet-update.sh --status",
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh && rm x",
];

// ── resolve the REAL contract CLI ───────────────────────────────────────────
const classifyCandidates = [
  process.env.FLEET_CLASSIFY_CLI_REAL,
  path.join(REPO, "ops", "scripts", "loop-gov-classify.py"),
  path.join(os.homedir(), ".steadfaste-fleet", "scripts", "loop-gov-classify.py"),
].filter(Boolean);
const classifyCli = classifyCandidates.find((p) => fs.existsSync(p));
if (!classifyCli) {
  console.error(`COULD NOT VERIFY: no loop-gov-classify.py found (looked in: ${classifyCandidates.join(", ")})`);
  process.exit(3);
}

function findJiti() {
  const roots = [process.env.PI_INSTALL_ROOT, path.join(os.homedir(), ".pi", "agent", "install")]
    .filter(Boolean);
  for (const root of roots) {
    const rel = path.join(root, "releases");
    if (!fs.existsSync(rel)) continue;
    for (const v of fs.readdirSync(rel).sort().reverse()) {
      const p = path.join(rel, v, "node_modules", "jiti", "lib", "jiti.cjs");
      if (fs.existsSync(p)) return p;
    }
  }
  return null;
}
const jitiPath = findJiti();
if (!jitiPath) {
  console.error("COULD NOT VERIFY: pi's jiti loader was not found — set PI_INSTALL_ROOT " +
    "(this host may use a binary/mise pi install)");
  process.exit(3);
}

// ── a LOCK stub that always refuses, so "allowed" can only come from classify ─
const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "cortex-parity-")));
const fixtureRepo = path.join(tmp, "fixture-repo");
fs.mkdirSync(path.join(fixtureRepo, ".git"), { recursive: true });
const callsLog = path.join(tmp, "calls.log");
const lockStub = path.join(tmp, "stub-lock.py");
fs.writeFileSync(lockStub, `import json, os, sys
with open(os.environ["GOV_STUB_LOG"], "a") as fh:
    fh.write("lock\\n")
print(json.dumps({"covered": False, "repo_path": "/tmp/fake-repo", "lock": None,
                  "live_lock_count": 0, "unscoped_locks": 0, "other_locks": [],
                  "note": "Not locked."}, indent=2))
sys.exit(1)
`);
process.env.FLEET_WRITE_GATE_CLI = path.join(REPO, "ops", "scripts", "lib", "write-gate.py");
process.env.FLEET_GOVERNANCE_CLI = lockStub;
process.env.FLEET_CLASSIFY_CLI = classifyCli;   // the REAL contract
process.env.FLEET_GOVERNANCE_PYTHON = PY;
process.env.FLEET_GOVERNANCE_LOG = path.join(tmp, "gov.log");
process.env.GOV_STUB_LOG = callsLog;
process.env.FLEET_SESSION_REPO = fixtureRepo;
process.env.FLEET_GOVERNANCE_STATE_DIR = path.join(tmp, "no-state");
delete process.env.FLEET_GOVERNANCE_DEBUG;

const createJiti = require(jitiPath).createJiti || require(jitiPath);
const jiti = createJiti(import.meta.url);

let register;
try {
  register = await jiti.import(EXT, { default: true });
} catch (err) {
  console.error(`COULD NOT VERIFY: the extension failed to LOAD: ${err}`);
  process.exit(3);
}
const hooks = {};
register({ on: (n, fn) => { hooks[n] = fn; }, registerTool: () => {} });
if (typeof hooks["tool_call"] !== "function") {
  console.error("COULD NOT VERIFY: the extension registered no tool_call handler");
  process.exit(3);
}

/** The contract's own verdict, asked of the REAL CLI. */
function contractVerdict(cmd) {
  const out = execFileSync(PY, [classifyCli, cmd], { encoding: "utf8", timeout: 30_000 });
  return JSON.parse(out);
}
const lockCalls = () => (fs.existsSync(callsLog)
  ? fs.readFileSync(callsLog, "utf8").split("\n").filter((l) => l.trim() === "lock").length
  : 0);

let mismatches = 0;
const rows = [];
for (const cmd of CORPUS) {
  let v;
  try {
    v = contractVerdict(cmd);
  } catch (err) {
    console.error(`COULD NOT VERIFY: the contract CLI failed on \`${cmd}\`: ${err}`);
    process.exit(3);
  }
  const dbMutation = v?.db_mutation === true;
  const sanctioned = (v?.sanctioned ?? null) !== null;
  const contractAllows = !dbMutation && (v?.read_only === true || sanctioned);

  const before = lockCalls();
  const res = await hooks["tool_call"]({
    type: "tool_call", toolCallId: "p1", toolName: "bash", input: { command: cmd },
  }, { cwd: fixtureRepo });
  const blocked = !!(res && res.block === true);
  const lockConsulted = lockCalls() > before;
  const agrees = blocked === !contractAllows;

  // Two extra invariants, asserted per case: an ALLOWED case must be lock-free
  // (the whole point of a read/sanctioned lane), and a blocked WRITE must have
  // reached the lock predicate (the gate asked, it did not guess).
  const laneOk = contractAllows ? !lockConsulted : true;
  const askedOk = (!contractAllows && !dbMutation) ? lockConsulted : true;
  if (!agrees || !laneOk || !askedOk) mismatches++;
  rows.push({
    cmd, contractAllows, blocked, lockConsulted, agrees, laneOk, askedOk,
    kind: dbMutation ? "db-mutation" : sanctioned ? "sanctioned" : v?.read_only ? "read" : "write",
  });
}

// ── report ──────────────────────────────────────────────────────────────────
console.log(`contract: ${classifyCli}`);
console.log(`adapter : ${EXT}\n`);
for (const r of rows) {
  const mark = r.agrees && r.laneOk && r.askedOk ? "✅" : "❌";
  const detail = r.agrees
    ? `adapter ${r.blocked ? "blocked" : "allowed"} == contract ${r.contractAllows ? "allows" : "blocks"}`
    : `DIVERGENCE: contract ${r.contractAllows ? "allows" : "blocks"}, adapter ${r.blocked ? "blocked" : "allowed"}`;
  console.log(`${mark} [${r.kind}] \`${r.cmd}\` — ${detail}` +
    (r.contractAllows && r.lockConsulted ? " (a lock-free lane must not consult the lock predicate)" : "") +
    (!r.contractAllows && !r.lockConsulted && r.askedOk === false ? " (a blocked write must consult the lock predicate)" : ""));
}

console.log("");
if (mismatches) {
  console.error(`❌ CLASSIFY PARITY BROKEN — ${mismatches} of ${CORPUS.length} case(s) disagree ` +
    "between the adapter and the shared contract.");
  process.exit(1);
}
console.log(`✅ CLASSIFY PARITY OK — ${CORPUS.length}/${CORPUS.length} cases agree with the shared contract.`);
