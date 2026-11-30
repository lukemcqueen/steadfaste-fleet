#!/usr/bin/env node
/**
 * verify-governance-extension.mjs — EXECUTE the pi write gate, don't grep it.
 *
 * A guard that greps cannot see a classifier's SHAPE: a gate whose `tool_call`
 * handler exists and whose file mentions "block" can still pass every write
 * through. So this loads the REAL extension through pi's OWN TypeScript loader,
 * hands it a stub `pi`, fires synthetic `tool_call` events, and asserts on the
 * DECISION the extension returns.
 *
 * SINCE CR4 THE ADAPTER HOLDS NO CLASSIFIER OF ITS OWN. It asks the shared
 * contract (`loop-gov-classify.py` → `write_class.py`) what a command IS, and
 * asks the shared lock predicate (`loop-gov.py check_repo_lock`) whether a lock
 * covers the repo. So the stub serves BOTH CLIs and answers the classification
 * from `GOV_STUB_CLASSIFY` (read | sanctioned | db | write | garbage | rc3).
 * WHICH command is which belongs to the parity driver
 * (`verify-classify-parity.mjs`), where the REAL contract decides.
 *
 * Pinned in BOTH directions, which is what makes it a guard rather than a happy
 * path:
 *   read       -> allowed, and the LOCK predicate is never spawned
 *   sanctioned -> allowed (a recovery lane is not a change)
 *   write      -> the lock is the gate: blocked uncovered, allowed covered
 *   db         -> refused outright, even while a lock covers the repo
 *   unverifiable (garbage, rc 3, CLI missing) -> blocked, fail CLOSED
 *
 * and it drives the commands an earlier plan would have missed: `cp`, `mv`,
 * `rm`, `tee`, `dd`, `mkdir`, `touch` contain NO shell metacharacter, so a gate
 * that classified by syntax let every one of them through. They are asserted
 * here by name.
 *
 * Hermetic: BOTH CLIs point at a throwaway stub, so the real governance store is
 * never consulted and no lock is touched.
 *
 *   node ops/install/harnesses/pi/verify-governance-extension.mjs
 *
 * Exit 0 = the gate is correct. Non-zero = it is broken, with the reason.
 */
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const require = createRequire(import.meta.url);
const HERE = path.dirname(fileURLToPath(import.meta.url));
// PI_GOV_EXT is the discrimination seam: point the guard at a deliberately
// broken copy and it MUST fail. A guard that has never failed on the broken
// artifact is a happy path, not a guard.
const EXT = process.env.PI_GOV_EXT ?? path.join(HERE, "extensions", "fleet-governance.ts");

const failures = [];
const note = (ok, msg) => {
  console.log(`${ok ? "✅" : "❌"} ${msg}`);
  if (!ok) failures.push(msg);
};

// ── locate pi's jiti loader (version-agnostic) ───────────────────────────────
function findJiti() {
  const roots = [
    process.env.PI_INSTALL_ROOT,
    path.join(os.homedir(), ".pi", "agent", "install"),
  ].filter(Boolean);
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
  console.log("❌ cannot find pi's jiti loader — SKIP: this host uses a binary/mise pi install " +
    "(set PI_INSTALL_ROOT to an npm-managed release with node_modules/jiti to run this guard)");
  console.log("EXTENSION SKIPPED");
  process.exit(0);
}
console.log(`jiti: ${jitiPath}`);
console.log(`ext : ${EXT}\n`);

// ── ONE stub serving BOTH CLIs, deciding from env, touching no store ────────
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cortex-gov-verify-"));
const callsLog = path.join(tmp, "calls.log");
const stubCli = path.join(tmp, "stub-loop-gov.py");
fs.writeFileSync(stubCli, `import json, os, sys
# argv[1] == "check_repo_lock"  => the LOCK predicate
# anything else                 => the CLASSIFY CLI: argv[1] is the command
# Every call is logged TAGGED so the verifier can tell which CLI ran.
arg = sys.argv[1] if len(sys.argv) > 1 else ""
with open(os.environ["GOV_STUB_LOG"], "a") as fh:
    fh.write(("lock\\n" if arg == "check_repo_lock" else "classify\\n"))
if arg == "check_repo_lock":
    mode = os.environ.get("GOV_STUB_MODE", "allowed")
    if mode == "allowed":
        print(json.dumps({"covered": True, "match": "path", "repo_path": "/tmp/fake-repo"}))
        sys.exit(0)
    if mode == "unavailable":
        print("governance is unavailable", file=sys.stderr)
        sys.exit(3)
    if mode == "refused-garbage":
        print("this is not json at all")
        sys.exit(1)
    others = [{"task_id": "other-project-task", "agent": "peer-agent",
               "session_id": "sess-other", "repo_path": "/tmp/some-other-repo",
               "status": "executing", "heartbeat_at": "2026-10-16T06:00:00Z"}]
    if mode == "refused-no-others":
        others = []
    if mode == "refused-unscoped":
        others = [{"task_id": "legacy-task", "agent": "legacy-agent",
                   "session_id": "sess-legacy", "repo_path": None,
                   "status": "executing", "heartbeat_at": "2026-10-16T06:00:00Z"}]
    if mode == "refused-long":
        others = [{"task_id": f"other-task-{i}", "agent": "peer-agent",
                   "session_id": f"sess-{i}", "repo_path": f"/tmp/some-other-repo-{i}",
                   "status": "executing", "heartbeat_at": "2026-10-16T06:00:00Z"}
                  for i in range(6)]
    print(json.dumps({"covered": False, "repo_path": "/tmp/fake-repo", "lock": None,
                      "live_lock_count": len(others),
                      "unscoped_locks": 1 if mode == "refused-unscoped" else 0,
                      "other_locks": others,
                      "note": "Not locked: no live governance lock covers this repo."}, indent=2))
    sys.exit(1)
cmode = os.environ.get("GOV_STUB_CLASSIFY", "write")
if cmode == "read":
    print(json.dumps({"read_only": True, "sanctioned": None, "db_mutation": False}))
    sys.exit(0)
if cmode == "sanctioned":
    print(json.dumps({"read_only": False, "sanctioned": "tmp_cleanup", "db_mutation": False}))
    sys.exit(0)
if cmode == "db":
    print(json.dumps({"read_only": False, "sanctioned": None, "db_mutation": True}))
    sys.exit(0)
if cmode == "garbage":
    print("not a verdict at all")
    sys.exit(0)
if cmode == "rc3":
    print("COULD NOT VERIFY: the contract was not found", file=sys.stderr)
    sys.exit(3)
print(json.dumps({"read_only": False, "sanctioned": None, "db_mutation": False}))
sys.exit(0)
`);

process.env.FLEET_GOVERNANCE_CLI = stubCli;
process.env.FLEET_CLASSIFY_CLI = stubCli;
process.env.FLEET_GOVERNANCE_PYTHON = process.env.FLEET_GOVERNANCE_PYTHON || "python3";
process.env.FLEET_GOVERNANCE_LOG = path.join(tmp, "gov.log");
process.env.GOV_STUB_LOG = callsLog;
process.env.FLEET_SESSION_REPO = "/tmp/fake-repo"; // deterministic; no git needed
delete process.env.FLEET_GOVERNANCE_DEBUG;

/** Calls of ONE kind. The log is TAGGED per call, so "the lock predicate was
 *  never consulted" is a claim about LOCK calls — not about all subprocesses,
 *  which would be false now that classification is delegated too. */
const calls = (kind) => (fs.existsSync(callsLog)
  ? fs.readFileSync(callsLog, "utf8").split("\n").filter((l) => l.trim() === kind).length
  : 0);
const lockCalls = () => calls("lock");
const classifyCalls = () => calls("classify");
const setClassify = (mode) => { process.env.GOV_STUB_CLASSIFY = mode; };

// ── load the REAL extension through pi's loader ─────────────────────────────
const createJiti = require(jitiPath).createJiti || require(jitiPath);
const jiti = createJiti(import.meta.url);

let register;
try {
  register = await jiti.import(EXT, { default: true });
} catch (err) {
  console.error(`❌ the extension failed to LOAD: ${err}`);
  process.exit(1);
}
note(typeof register === "function", "extension default export is a function (pi registers it)");
if (typeof register !== "function") {
  console.error(failures.join("\n"));
  process.exit(1);
}

// ── a stub `pi` that captures the handlers ─────────────────────────────────
const hooks = {};
const tools = [];
const pi = {
  on: (name, fn) => { hooks[name] = fn; },
  registerTool: (def) => { tools.push(def); },
};
try {
  register(pi);
} catch (err) {
  console.error(`❌ registering the extension threw: ${err}`);
  process.exit(1);
}

note(typeof hooks["tool_call"] === "function",
     "the gate registers a `tool_call` handler (this is what pi's native tools were missing)");
if (typeof hooks["tool_call"] !== "function") {
  console.error(failures.join("\n"));
  process.exit(1);
}

/** Drive one synthetic tool call. Returns {blocked, reason}. */
async function call(toolName, input) {
  const res = await hooks["tool_call"]({ type: "tool_call", toolCallId: "t1", toolName, input });
  return {
    blocked: !!(res && res.block === true),
    reason: String((res && res.reason) || ""),
  };
}

// ── 1. LOCKED + write-class: writes pass (the lock is the gate) ─────────────
process.env.GOV_STUB_MODE = "allowed";
setClassify("write");
let r = await call("write", { file_path: "/tmp/fake-repo/x.txt", content: "hi" });
note(!r.blocked, "covered by a live lock => write ALLOWED");
r = await call("edit", { file_path: "/tmp/fake-repo/x.txt" });
note(!r.blocked, "covered by a live lock => edit ALLOWED");
r = await call("bash", { command: "cp a b" });
note(!r.blocked, "covered by a live lock => write-classified bash ALLOWED (the lock is the gate, not the classifier)");

// ── 2. UNLOCKED: lock creation is the sole bootstrap exception ──────────────
process.env.GOV_STUB_MODE = "refused";
setClassify("write");
// POSITIVE CONTROL for the absence-claim below (independent reviewer finding:
// "the bootstrap bypass test is vacuously true"). "the bootstrap did not call
// check_repo_lock" is satisfied by a counter that never moves for ANYTHING, so
// first prove an ordinary governed write DOES consult the lock predicate.
const beforeControl = lockCalls();
r = await call("write", { file_path: "/tmp/fake-repo/x.txt", content: "hi" });
note(r.blocked && lockCalls() > beforeControl,
     "positive control: a governed write DOES invoke the governance CLI (the counter moves)");
const beforeBootstrap = lockCalls();
for (const [repo, options] of [
  ["/tmp/project-a", ""],
  ["/tmp/project-b", "--repo /tmp/project-b "],
]) {
  const payload = JSON.stringify({ task_id: "cross-repo", description: "open target lock", repo_path: repo });
  r = await call("bash", { command: `python3 ${stubCli} ${options}begin_change '${payload}'` });
  note(!r.blocked, `explicit-repo begin_change bootstraps target ${repo}`);
}
note(lockCalls() === beforeBootstrap, "explicit-repo begin_change does not call check_repo_lock");
// The exception is scoped by the SHAPE of the call — configured CLI, standalone
// begin_change, an ABSOLUTE explicit repo_path — not by the target's existence.
// The gate does not probe the filesystem for it (a subprocess per write), a lock
// on a path that does not exist authorises nothing because check_repo_lock
// matches by path, and the CLI rejects a bad target itself. Pinned as a
// DECISION so the next reader sees it is deliberate rather than overlooked.
r = await call("bash", { command: `python3 ${stubCli} begin_change '{"task_id":"phantom","description":"d","repo_path":"/tmp/nonexistent-target-repo"}'` });
note(!r.blocked, "an absolute repo_path the gate cannot see is still bootstrapped (existence is the CLI's check, not the gate's)");
for (const cmd of [
  `python3 ${stubCli} begin_change '{"task_id":"missing-repo"}'`,
  `python3 ${stubCli} begin_change '{"task_id":"relative-repo","repo_path":"projects/app"}'`,
  `python3 ${stubCli} begin_change '{not-json}'`,
  `python3 ${stubCli} begin_change '{"task_id":"other","repo_path":"/tmp/fake-repo"}' && rm x`,
  `python3 ${stubCli} end_change '{"task_id":"cross-repo","repo_path":"/tmp/fake-repo"}'`,
  `python3 /tmp/not-the-configured-cli.py begin_change '{"task_id":"other","repo_path":"/tmp/fake-repo"}'`,
]) {
  r = await call("bash", { command: cmd });
  note(r.blocked, `uncovered non-bootstrap governance/write command remains blocked: ${cmd}`);
}
r = await call("write", { file_path: "/tmp/fake-repo/x.txt", content: "hi" });
note(r.blocked, "NO lock => write BLOCKED");
note(r.reason.includes("GOVERNANCE LOCK REQUIRED"),
     "the block names the gate (GOVERNANCE LOCK REQUIRED)");
note(r.reason.includes("begin_change"),
     "the block names the remedy (begin_change) — a block an agent cannot act on is a deadlock");
note(r.reason.includes("different repository") && r.reason.includes("explicit repo_path"),
     "the refusal explains how to open a lock for cross-repository work");

r = await call("edit", { file_path: "/tmp/fake-repo/x.txt" });
note(r.blocked, "NO lock => edit BLOCKED");

// ── 2b. the refusal NAMES the live lock that does not cover this repo ───────
// A block that prints `live_lock_count: 1` beside `covered: false` and names
// nothing leaves the reader unable to tell a broken gate from someone else's
// lock. Asserted on the RENDERED line (a format the raw JSON cannot produce),
// not merely on the path appearing somewhere.
note(r.reason.includes("Live locks on this host — none covers this repo:"),
     "the refusal names the locks that do NOT cover this repo");
note(r.reason.includes("  - /tmp/some-other-repo  (task: other-project-task, agent: peer-agent)"),
     "each named lock shows its repo, task and agent — the reader learns whose lock it is");

// nothing to name => no section (a section that always prints is noise)
process.env.GOV_STUB_MODE = "refused-no-others";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.blocked, "NO lock and no other live lock => write still BLOCKED");
note(!r.reason.includes("none covers this repo"),
     "no live locks exist => the named-lock section is ABSENT");

// a legacy lock that records no repo_path is named as covering nothing
process.env.GOV_STUB_MODE = "refused-unscoped";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.reason.includes("(records no repo_path — covers nothing)"),
     "a lock with no repo_path is named as covering NOTHING, not silently dropped");

// ── 2c. many locks: the list is capped AND the raw JSON says what it cut ────
process.env.GOV_STUB_MODE = "refused-no-others";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(!r.reason.includes("more line(s) omitted"),
     "a short detail carries no omission notice (the notice means something)");
process.env.GOV_STUB_MODE = "refused-long";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.reason.includes("… and 3 more"),
     "six live locks => three named plus an explicit remainder, not a wall of paths");
note(r.reason.includes("more line(s) omitted"),
     "a bounded JSON block discloses what it cut — a silent cut reads as a whole block");

// an unparseable detail must neither crash the gate nor invent a section
process.env.GOV_STUB_MODE = "refused-garbage";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.blocked, "unparseable governance detail => write still BLOCKED (fail closed)");
note(r.reason.includes("GOVERNANCE LOCK REQUIRED") && !r.reason.includes("none covers this repo"),
     "unparseable detail => no named-lock section is invented, and the refusal still reads");
process.env.GOV_STUB_MODE = "refused";

// ── 2d. the recovery lane: the sanctioned deploy survives a DOWN contract ──
// A contract that cannot be reached must not make the host unrecoverable, so the
// ONE sanctioned updater invocation is an exact literal here too. Classify is
// answering rc 3 (the contract is down) for these, so nothing but the literal
// can pass — and the non-sanctioned shapes must still be refused.
setClassify("rc3");
for (const cmd of [
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
  "~/steadfaste-fleet/ops/scripts/fleet-update.sh --status",
]) {
  r = await call("bash", { command: cmd });
  note(!r.blocked, `with the contract DOWN, the sanctioned recovery lane still runs: \`${cmd}\``);
}
for (const cmd of [
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh | tail -5",
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh && rm x",
  "bash ~/other/ops/scripts/fleet-update.sh",
]) {
  r = await call("bash", { command: cmd });
  note(r.blocked, `a NON-sanctioned updater shape is still refused: \`${cmd}\``);
}
setClassify("write");

// ── 2e. a db-mutation verdict is an outright refusal, lock or no lock ──────
process.env.GOV_STUB_MODE = "allowed"; // even WITH a live lock covering the repo
setClassify("db");
r = await call("bash", { command: `sqlite3 /tmp/gov.db "DELETE FROM cycles;"` });
note(r.blocked, "a db-mutation verdict is REFUSED even while a lock covers the repo");
note(r.reason.includes("APPEND-ONLY"), "the db-mutation refusal says the store is append-only");
setClassify("write");
process.env.GOV_STUB_MODE = "refused";

// ── 2f. classification failures fail CLOSED ───────────────────────────────
setClassify("garbage");
r = await call("bash", { command: "ls" });
note(r.blocked, "an unparseable classification => bash BLOCKED (fail CLOSED)");
note(r.reason.includes("WRITE-CLASSIFICATION UNAVAILABLE"),
     "the refusal names the classification as unavailable");
note(r.reason.includes("THE COST"), "that refusal states what it costs");
setClassify("rc3");
r = await call("bash", { command: "ls" });
note(r.blocked, "classify rc=3 (contract unavailable) => bash BLOCKED (fail CLOSED)");
const savedClassifyCli = process.env.FLEET_CLASSIFY_CLI;
process.env.FLEET_CLASSIFY_CLI = path.join(tmp, "does-not-exist.py");
r = await call("bash", { command: "ls" });
note(r.blocked, "classify CLI missing => bash BLOCKED (fail CLOSED, not a silent pass)");
process.env.FLEET_CLASSIFY_CLI = savedClassifyCli;
setClassify("write");

// ── 3. the ADV-1 case: write commands with NO metacharacter ─────────────────
// The STUB answers "write" for these; that the CONTRACT really classifies each
// one this way is asserted by the parity driver against the real contract.
for (const cmd of [
  "cp a b", "mv a b", "rm -rf /tmp/fake-repo/x", "tee /tmp/fake-repo/out",
  "dd if=/dev/zero of=/tmp/fake-repo/blob bs=1 count=1", "mkdir /tmp/fake-repo/newdir",
  "touch /tmp/fake-repo/newfile", "ln -s a b", "truncate -s 0 f", "install a b",
  "python3 -c import_os", "sh -c echo", "git commit -m x", "git push", "git checkout main",
  "git branch newbranch", "git tag v9", "git fetch origin main",
  "git -C /tmp/fake-repo commit -m x", "git reflog delete HEAD@{1}",
  "git reflog expire --expire=now --all",
  // docker/systemctl WRITE subcommands stay gated now the name is familiar
  "docker run -d app", "docker exec -it app sh", "docker rm app", "docker build .",
  "docker compose up -d", "docker compose down", "docker start app", "docker stop app",
  "systemctl start app", "systemctl restart app", "systemctl enable app", "systemctl daemon-reload",
  // mutating flags INSIDE a read primitive
  "find . -exec rm {} +", "sort -o out f", "date -s 2026-01-01", "journalctl --vacuum-time=1d",
  "env bash -c x", "hostname newname", "curl -s https://example.com/api -d data=1", "pip install foo",
]) {
  const res = await call("bash", { command: cmd });
  note(res.blocked, `NO lock => bash WRITE-CLASSIFIED blocked: \`${cmd}\``);
}
for (const cmd of ["cat f > out", "echo hi > f", "ls && rm x", "ls | sh", "ls; echo $(pwd)"]) {
  const res = await call("bash", { command: cmd });
  note(res.blocked, `NO lock => COMPOUND-with-write/bash-branch blocked: \`${cmd}\``);
}

// ── 4. read-class + sanctioned: lock-free, and the LOCK CLI is untouched ────
// The verdict comes from the contract, so a read DOES spawn the classify CLI —
// what must NOT happen is a lock call, or the read is not really lock-free.
setClassify("read");
const before = lockCalls();
const beforeClassify = classifyCalls();
for (const cmd of ["ls -la /tmp/fake-repo", "cat /tmp/fake-repo/x", "grep -rn TODO .",
                   "git status --short", "git log --oneline -5", "git branch -a",
                   "git diff HEAD", "git ls-remote origin main",
                   "git ls-remote --exit-code origin main", "git show-ref --heads",
                   "git -C /tmp/fake-repo status", "git -C /tmp/fake-repo ls-remote origin main",
                   "git --no-pager log --oneline -5",
                   "git reflog", "git reflog show", "git reflog --date=iso",
                   "find . -name '*.py'",
                   // investigation tools an agent needs without a lock
                   "docker ps", "docker logs pull_cn2_ack", "docker inspect worker",
                   "docker images", "docker stats --no-stream", "docker compose ps",
                   "docker compose logs worker", "journalctl -u hermes-gateway", "ss -ltn",
                   "free -h", "uptime", "systemctl status hermes-gateway", "curl -s https://localhost:8903/health",
                   "env FLEET_SESSION_REPO=/x", "printenv OPENROUTER_API_KEY", "pip list"]) {
  const res = await call("bash", { command: cmd });
  note(!res.blocked, `read-only bash stays lock-free: \`${cmd}\``);
}
for (const cmd of ["ls | grep foo", "git log | head -5", "docker logs app | tail -20", "echo hi; ls", "ss -ltn | grep :80 && df -h"]) {
  const res = await call("bash", { command: cmd });
  note(!res.blocked, `read-only COMPOUND stays lock-free: \`${cmd}\``);
}
for (const tool of ["read", "grep", "find", "ls"]) {
  const res = await call(tool, { path: "/tmp/fake-repo/x" });
  note(!res.blocked, `read-only tool stays lock-free: ${tool}`);
}
note(lockCalls() === before,
     "read-only work never spawned the governance CLI (a lock-free read costs nothing)");
note(classifyCalls() > beforeClassify,
     "the verdict came from the SHARED contract — the classify CLI was consulted");

// a sanctioned verdict is lock-free, exactly as on the Hermes side
setClassify("sanctioned");
const beforeSanctioned = lockCalls();
r = await call("bash", { command: "rm -f /tmp/x /tmp/y && echo cleaned" });
note(!r.blocked, "a sanctioned verdict (tmp_cleanup) is lock-free, exactly as on the Hermes side");
note(lockCalls() === beforeSanctioned, "a sanctioned command does not consult the lock predicate either");

// ── 5. custom / MCP tools are NOT pi's write surface — they pass ────────────
setClassify("write");
r = await call("begin_change", { task_id: "x", description: "y" });
note(!r.blocked, "a non-native (MCP/custom) tool passes — this gate covers pi's own write surface");

// ── 6. governance UNAVAILABLE => fail CLOSED ───────────────────────────────
process.env.GOV_STUB_MODE = "unavailable";
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.blocked, "governance UNAVAILABLE => write BLOCKED (fail CLOSED, never fail open)");
note(r.reason.includes("GOVERNANCE UNAVAILABLE"), "the unavailable block says so explicitly");
note(r.reason.includes("THE COST"), "the unavailable block states what the refusal costs");

// ── 7. the LOCK CLI missing entirely => fail CLOSED ───────────────────────
process.env.FLEET_GOVERNANCE_CLI = path.join(tmp, "does-not-exist.py");
r = await call("write", { file_path: "/tmp/fake-repo/x.txt" });
note(r.blocked, "governance CLI missing => write BLOCKED (fail CLOSED, not a silent pass)");
process.env.FLEET_GOVERNANCE_CLI = stubCli;
process.env.GOV_STUB_MODE = "refused";

// ── 8. no repo resolvable => fail CLOSED ──────────────────────────────────
delete process.env.FLEET_SESSION_REPO;
const cwdBefore = process.cwd();
const nonRepo = fs.mkdtempSync(path.join(os.tmpdir(), "not-a-repo-"));
process.chdir(nonRepo);
r = await call("write", { file_path: "/tmp/x.txt" });
process.chdir(cwdBefore);
note(r.blocked, "no repo + no FLEET_SESSION_REPO => write BLOCKED (nothing to govern)");
note(r.reason.includes("CANNOT DETERMINE THE REPO"), "the unresolved block says which one is missing");
process.env.FLEET_SESSION_REPO = "/tmp/fake-repo";

// ── 8b. a call that NAMES a path inside a repo RESOLVES it (the args leg) ──
// Measured on a macOS host (pi, titus, 2026-10-18): the gate consulted only the
// env var and pi's own cwd, so a session launched outside the checkout was
// refused with "CANNOT DETERMINE THE REPO" — a dead end, because the one command
// that would have proven the repo was itself the write being blocked.
delete process.env.FLEET_SESSION_REPO;
const argsRepo = fs.mkdtempSync(path.join(os.tmpdir(), "args-leg-repo-"));
require("node:child_process").execFileSync("git", ["init", "-q", argsRepo]);
process.chdir(nonRepo);
r = await call("write", { file_path: `${argsRepo}/address-args-leg.txt` });
process.chdir(cwdBefore);
note(!String(r.reason || "").includes("CANNOT DETERMINE THE REPO"),
     "a write that NAMES a path inside a repo resolves that repo from the call's own args " +
     "(env unset, cwd outside the repo)");
try { fs.rmSync(argsRepo, { recursive: true, force: true }); } catch { /* best effort */ }

// ── 8c. git NOT on PATH: the repo is still found (#2) ─────────────────────
// The lookup used to depend entirely on git being callable from THIS process; a
// launcher with a stripped PATH made every lookup fail while git worked in the
// operator's own shell. Finding where a repo STARTS needs no git — only READING
// it does — so the walk upward must carry it alone.
const fsRepo = fs.mkdtempSync(path.join(os.tmpdir(), "fs-walk-repo-"));
fs.mkdirSync(path.join(fsRepo, ".git"));       // .git present, no git binary required
const savedPath = process.env.PATH;
delete process.env.FLEET_SESSION_REPO;
process.env.PATH = "/nonexistent-bin";          // git cannot be executed at all
try {
  process.chdir(nonRepo);
  r = await call("write", { file_path: `${fsRepo}/nested/file.txt` });
} finally {
  process.env.PATH = savedPath;
  process.chdir(cwdBefore);
}
note(!String(r.reason || "").includes("CANNOT DETERMINE THE REPO"),
     "with git absent from PATH, a repo is STILL found by walking up for .git");
try { fs.rmSync(fsRepo, { recursive: true, force: true }); } catch { /* best effort */ }
process.env.FLEET_SESSION_REPO = "/tmp/fake-repo";

// ── 9. the adapter registers NO tools and holds NO classifier of its own ───
note(tools.length === 0,
     `the gate registers ZERO tools (got ${tools.length}) — it is an adapter over the shared implementation, not a second surface`);
const src = fs.readFileSync(EXT, "utf8");
const dead = ["READ_ONLY_COMMANDS", "READ_ONLY_GIT", "READ_ONLY_SYSTEMCTL", "isReadOnlySingle",
              "allSegmentsReadOnly", "COMPOUND_WRITE_CHARS", "toolNeedsLock", "curlReadOnly",
              "gitArgsReadOnly"]
  .filter((s) => src.includes(s));
note(dead.length === 0,
     `the adapter holds NO local classifier table (found: ${dead.length ? dead.join(", ") : "none"})`);
note(src.includes("loop-gov-classify"),
     "the adapter names the shared classify CLI it delegates to");

// ── cleanup + verdict ──────────────────────────────────────────────────────
try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* best effort */ }
try { fs.rmSync(nonRepo, { recursive: true, force: true }); } catch { /* best effort */ }

console.log("");
if (failures.length) {
  console.error(`❌ GOVERNANCE GATE BROKEN — ${failures.length} check(s) failed:`);
  for (const f of failures) console.error(`   - ${f}`);
  process.exit(1);
}
console.log("✅ GOVERNANCE GATE OK — pi's native write tools are gated on the shared implementation.");
