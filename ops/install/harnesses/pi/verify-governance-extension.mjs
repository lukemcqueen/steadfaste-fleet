#!/usr/bin/env node
/**
 * verify-governance-extension.mjs — EXECUTE the pi write gate, don't grep it.
 *
 * Loads the REAL extension through pi's OWN TypeScript loader, fires `tool_call` events at it and
 * asserts on the DECISION it returns. The extension is a translator, so this checks what only it
 * can get wrong: which tools it gates, the event it hands to the shared gate, that a refusal
 * reaches the agent, that no verdict is a block, and the two recovery literals.
 *
 * The decisions themselves belong to ops/scripts/lib/write-gate.py and are tested in
 * tests/test_write_gate_core.py. The gate run here is the repo's copy, never the deployed one, with
 * one stub serving both CLIs it asks: GOV_STUB_MODE answers `check_repo_lock` (allowed | refused |
 * unavailable), GOV_STUB_CLASSIFY answers the classification (read | sanctioned | db | write |
 * garbage | rc3). WHICH command is which is the parity driver's job (verify-classify-parity.mjs).
 *
 *   node ops/install/harnesses/pi/verify-governance-extension.mjs
 *
 * PI_GOV_EXT and PI_GOV_CORE point it at another copy of the extension or of the gate:
 * tests/test_pi_governance_gate.py uses them to prove that a broken copy FAILS. PI_GOV_STOP_AT names
 * one check by the start of its message: the run ends, as a failure, when THAT check fails. Any other
 * result changes nothing, so it can never turn a failure into a pass.
 * No real store is consulted and no lock is touched. Takes about 30 s: one check waits out the
 * extension's own time limit.
 *
 * Exit 0 = the gate is correct. Non-zero = it is broken, with the reason.
 */
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const require = createRequire(import.meta.url);
const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "../../../..");
const EXT = process.env.PI_GOV_EXT ?? path.join(HERE, "extensions", "fleet-governance.ts");
const CORE = process.env.PI_GOV_CORE ?? path.join(REPO, "ops", "scripts", "lib", "write-gate.py");

const STOP_AT = process.env.PI_GOV_STOP_AT;
const failures = [];
const note = (ok, msg) => {
  console.log(`${ok ? "✅" : "❌"} ${msg}`);
  if (!ok) failures.push(msg);
  if (!ok && STOP_AT && msg.startsWith(STOP_AT)) finish();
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
console.log(`ext : ${EXT}`);
console.log(`gate: ${CORE}\n`);

// ── fixtures: a repo, a directory in no repo, the stub CLIs, a broken gate ──
const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "cortex-gov-verify-")));
const repo = path.join(tmp, "fixture-repo");
const outside = path.join(tmp, "outside");
fs.mkdirSync(path.join(repo, ".git"), { recursive: true });
fs.mkdirSync(outside);
const inRepo = path.join(repo, "x.txt");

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
        print(json.dumps({"covered": True, "match": "path"}))
        sys.exit(0)
    if mode == "unavailable":
        print("governance is unavailable", file=sys.stderr)
        sys.exit(3)
    print(json.dumps({"covered": False, "lock": None, "live_lock_count": 1,
                      "other_locks": [{"task_id": "other-project-task", "agent": "peer-agent",
                                       "repo_path": "/tmp/some-other-repo"}]}))
    sys.exit(1)
cmode = os.environ.get("GOV_STUB_CLASSIFY", "write")
if cmode == "garbage":
    print("not a verdict at all")
    sys.exit(0)
if cmode == "rc3":
    print("COULD NOT VERIFY: the contract was not found", file=sys.stderr)
    sys.exit(3)
print(json.dumps({"read_only": cmode == "read", "db_mutation": cmode == "db",
                  "sanctioned": "tmp_cleanup" if cmode == "sanctioned" else None}))
`);

// A gate that is not the shared one: it records the event, or fails in the named way. A failing
// mode that prints a verdict prints ALLOW, so a caller that ignores the failure is caught.
const eventFile = path.join(tmp, "event.json");
const hangPid = path.join(tmp, "hang.pid");
const fakeCore = path.join(tmp, "fake-gate.py");
fs.writeFileSync(fakeCore, `import os, subprocess, sys
mode = os.environ["GOV_FAKE_CORE"]
event = sys.stdin.read()
allow = '{"decision": "allow", "reason": "fake"}'
if mode == "record":
    open(os.environ["GOV_EVENT_FILE"], "w").write(event)
    print(allow)
elif mode == "exit2":
    print(allow)
    sys.stderr.write("the gate broke like this")
    sys.exit(2)
elif mode == "garbage":
    print("allow")
elif mode == "undecided":
    print('{"decision": "maybe"}')
elif mode == "hang":
    # The grandchild inherits the pipe: killing only the child would not end the wait.
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(os.environ["GOV_HANG_PID"], "w").write(str(p.pid))
    p.wait()
    print(allow)
`);

const PYTHON = process.env.FLEET_GOVERNANCE_PYTHON || "python3";
Object.assign(process.env, {
  FLEET_WRITE_GATE_CLI: CORE,
  FLEET_GOVERNANCE_CLI: stubCli,
  FLEET_CLASSIFY_CLI: stubCli,
  FLEET_GOVERNANCE_PYTHON: PYTHON,
  FLEET_GOVERNANCE_STATE_DIR: path.join(tmp, "state"),
  FLEET_GOVERNANCE_LOG: path.join(tmp, "gov.log"),
  FLEET_SESSION_REPO: repo,
  GOV_STUB_LOG: callsLog,
  GOV_EVENT_FILE: eventFile,
  GOV_HANG_PID: hangPid,
});
delete process.env.FLEET_GOVERNANCE_DEBUG;
delete process.env.FLEET_RECEIPT_CLI;
fs.mkdirSync(process.env.FLEET_GOVERNANCE_STATE_DIR);

const calls = (kind) => (fs.existsSync(callsLog)
  ? fs.readFileSync(callsLog, "utf8").split("\n").filter((l) => l.trim() === kind).length
  : 0);
const lockCalls = () => calls("lock");
const classifyCalls = () => calls("classify");
const setLock = (mode) => { process.env.GOV_STUB_MODE = mode; };
const setClassify = (mode) => { process.env.GOV_STUB_CLASSIFY = mode; };

/** Run `fn` with some variables changed (null = unset). The extension reads its environment when it
 *  spawns the gate, so the change reaches it. */
async function withEnv(vars, fn) {
  const saved = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]));
  const set = (k, v) => { if (v == null) delete process.env[k]; else process.env[k] = v; };
  for (const [k, v] of Object.entries(vars)) set(k, v);
  try {
    return await fn();
  } finally {
    for (const [k, v] of Object.entries(saved)) set(k, v);
  }
}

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

const hooks = {};
const tools = [];
try {
  register({
    on: (name, fn) => { hooks[name] = fn; },
    registerTool: (def) => { tools.push(def); },
  });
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
note(tools.length === 0,
     `the gate registers ZERO tools (got ${tools.length}) — it is an adapter, not a second surface`);

/** Drive one synthetic tool call. A handler that throws blocks the call in pi too. */
async function call(toolName, input, cwd = repo) {
  let res;
  try {
    res = await hooks["tool_call"]({ type: "tool_call", toolCallId: "t1", toolName, input }, { cwd });
  } catch (err) {
    return { blocked: true, reason: `the handler threw: ${err}` };
  }
  return { blocked: res?.block === true, reason: String(res?.reason || "") };
}
const bash = (command, cwd) => call("bash", { command }, cwd);

// The one check that needs the full time limit runs beside all the others. The gate's environment
// is fixed at the spawn, inside this first synchronous step.
// The limit is the shipped extension's 30 s. PI_GOV_LIMIT_MS names another one only for a COPY whose
// limit was shortened to match (the mutant runs of tests/test_pi_governance_gate.py, which would
// otherwise each wait 30 s for this one check); given with the shipped extension the check fails.
const LIMIT_MS = Number(process.env.PI_GOV_LIMIT_MS ?? 30_000);
const hangStart = Date.now();
const hanging = withEnv({ FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "hang" }, () => {
  const pending = call("write", { path: inRepo }).then((r) => ({ ...r, ms: Date.now() - hangStart }));
  return { pending };
});
const { pending: hangResult } = await hanging;

let r;

// ── 1. the event handed to the gate, and the tools that get none ────────────
await withEnv({ FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "record" }, async () => {
  const home = os.homedir();
  for (const [toolName, input, want] of [
    ["bash", { command: "cp a b" }, { kind: "shell", command: "cp a b" }],
    ["powershell", { command: "rm x" }, { kind: "shell", command: "rm x" }],
    ["write", { path: "/abs/a", content: "secret text" }, { kind: "write", paths: ["/abs/a"] }],
    ["edit", { path: "sub/../b", edits: [] }, { kind: "write", paths: [path.join(repo, "b")] }],
    ["write", { path: "~/c" }, { kind: "write", paths: [path.join(home, "c")] }],
    ["write", { path: "~other/c" }, { kind: "write", paths: [path.join(repo, "~other/c")] }],
    ["write", { path: "file:///abs/d%20e" }, { kind: "write", paths: ["/abs/d e"] }],
  ]) {
    fs.rmSync(eventFile, { force: true });
    await call(toolName, input);
    const sent = fs.existsSync(eventFile) ? fs.readFileSync(eventFile, "utf8") : "(nothing)";
    let same = false;
    try {
      const { kind, command, paths, harness, cwd, ...rest } = JSON.parse(sent);
      same = JSON.stringify({ kind, command, paths }) ===
        JSON.stringify({ kind: want.kind, command: want.command, paths: want.paths }) &&
        harness === "pi" && cwd === repo && Object.keys(rest).length === 0;
    } catch { /* nothing usable was sent */ }
    note(same, `${toolName} ${JSON.stringify(input)} reaches the gate as ${JSON.stringify(want)}` +
      (same ? "" : ` — sent: ${sent}`));
  }
  fs.rmSync(eventFile, { force: true });
  for (const tool of ["read", "grep", "find", "ls"]) {
    r = await call(tool, { path: inRepo });
    note(!r.blocked, `read-only tool stays lock-free: ${tool}`);
  }
  r = await call("begin_change", { task_id: "x", description: "y" });
  note(!r.blocked, "a non-native (MCP/custom) tool passes — this gate covers pi's own write surface");
  note(!fs.existsSync(eventFile), "a tool that writes nothing never spawns the gate");
});

// ── 2. covered by a live lock ───────────────────────────────────────────────
setLock("allowed");
setClassify("write");
r = await call("write", { path: inRepo, content: "hi" });
note(!r.blocked, "covered by a live lock => write ALLOWED");
r = await call("edit", { path: inRepo });
note(!r.blocked, "covered by a live lock => edit ALLOWED");
r = await bash("cp a b");
note(!r.blocked, "covered by a live lock => write-classified bash ALLOWED (the lock is the gate, not the classifier)");
setClassify("db");
r = await bash(`sqlite3 /tmp/gov.db "DELETE FROM cycles;"`);
note(r.blocked && r.reason.includes("APPEND-ONLY"),
     "a db-mutation verdict is REFUSED even while a lock covers the repo");
setClassify("write");

// ── 3. no lock: refused, with the gate's own message ────────────────────────
setLock("refused");
const beforeControl = lockCalls();
r = await call("write", { path: inRepo, content: "hi" });
note(r.blocked && lockCalls() > beforeControl,
     "positive control: a governed write DOES invoke the governance CLI (the counter moves)");
note(r.blocked, "NO lock => write BLOCKED");
note(r.reason.includes("GOVERNANCE LOCK REQUIRED") && r.reason.includes(`Repo: ${repo}\n`),
     "the block is the gate's message: it names the gate and the repo");
note(r.reason.includes("begin_change"),
     "the block names the remedy (begin_change) — a block an agent cannot act on is a deadlock");
note(r.reason.includes("different repository") && r.reason.includes("name that repo in repo_path"),
     "the refusal explains how to open a lock for cross-repository work");
note(r.reason.includes("  - /tmp/some-other-repo  (task: other-project-task, agent: peer-agent)"),
     "the refusal names the locks that do NOT cover this repo");
r = await call("edit", { path: inRepo });
note(r.blocked, "NO lock => edit BLOCKED");

// write commands with no shell metacharacter, and mutating flags inside a read primitive
for (const cmd of [
  "cp a b", "mv a b", "rm -rf /tmp/fake-repo/x", "tee /tmp/fake-repo/out",
  "dd if=/dev/zero of=/tmp/fake-repo/blob bs=1 count=1", "mkdir /tmp/fake-repo/newdir",
  "touch /tmp/fake-repo/newfile", "python3 -c import_os", "git commit -m x", "git push",
  "git fetch origin main", "git -C /tmp/fake-repo commit -m x", "git reflog delete HEAD@{1}",
  "git reflog expire --expire=now --all", "docker rm app", "systemctl restart app",
  "find . -exec rm {} +", "cat f > out", "ls && rm x", "ls | sh", "ls; echo $(pwd)",
]) {
  r = await bash(cmd);
  note(r.blocked, `NO lock => bash WRITE-CLASSIFIED blocked: \`${cmd}\``);
}

// ── 4. read-class and sanctioned: lock-free ─────────────────────────────────
setClassify("read");
const beforeLock = lockCalls();
const beforeClassify = classifyCalls();
for (const cmd of ["ls -la /tmp/fake-repo", "git status --short", "git ls-remote origin main",
                   "git ls-remote --exit-code origin main", "git -C /tmp/fake-repo status",
                   "git -C /tmp/fake-repo ls-remote origin main", "git --no-pager log --oneline -5",
                   "git reflog", "git reflog show", "docker ps", "git log | head -5"]) {
  r = await bash(cmd);
  note(!r.blocked, `read-only bash stays lock-free: \`${cmd}\``);
}
setClassify("sanctioned");
r = await bash("rm -f /tmp/x /tmp/y && echo cleaned");
note(!r.blocked, "a sanctioned verdict (tmp_cleanup) is lock-free, exactly as on the Hermes side");
note(lockCalls() === beforeLock, "read-only and sanctioned work never asked the lock predicate");
note(classifyCalls() > beforeClassify,
     "the verdict came from the SHARED contract — the classify CLI was consulted");
setClassify("write");

// ── 5. opening a lock ───────────────────────────────────────────────────────
const beginChange = (target, options = "") => `python3 ${stubCli} ${options}begin_change ` +
  `'${JSON.stringify({ task_id: "t", description: "d", repo_path: target })}'`;
const beforeBootstrap = lockCalls();
for (const [target, options] of [["/tmp/project-a", ""], ["/tmp/project-b", "--repo /tmp/project-b "]]) {
  r = await bash(beginChange(target, options));
  note(!r.blocked, `explicit-repo begin_change bootstraps target ${target}`);
}
r = await bash(beginChange("/tmp/nonexistent-target-repo"));
note(!r.blocked, "an absolute repo_path the gate cannot see is still bootstrapped (existence is the CLI's check, not the gate's)");
note(lockCalls() === beforeBootstrap, "explicit-repo begin_change does not call check_repo_lock");
const notBootstrap = [
  `python3 ${stubCli} begin_change '{"task_id":"missing-repo"}'`,
  `python3 ${stubCli} begin_change '{"task_id":"relative-repo","repo_path":"projects/app"}'`,
  `python3 ${stubCli} begin_change '{not-json}'`,
  `${beginChange("/tmp/fake-repo")} && rm x`,
  `python3 ${stubCli} end_change '{"task_id":"cross-repo","repo_path":"/tmp/fake-repo"}'`,
  `python3 /tmp/not-the-configured-cli.py begin_change '{"task_id":"other","repo_path":"/tmp/fake-repo"}'`,
];
notBootstrap.push(
  beginChange("/tmp/fake-repo", "--repo $(touch${IFS}x) "),
  beginChange("/tmp/fake-repo", "--repo `touch${IFS}x` "),
);
for (const cmd of notBootstrap) {
  r = await bash(cmd);
  note(r.blocked, `uncovered non-bootstrap governance/write command remains blocked: ${cmd}`);
}

// ── 6. attribution follows the gate: files by their path, shell by the cwd ──
r = await call("write", { path: inRepo }, outside);
note(r.blocked, "a write that NAMES a path inside a repo is checked against that repo, whatever the cwd");
r = await call("write", { path: `@${inRepo}` }, outside);
note(r.blocked, "a path with a leading @ is also checked without it, in case pi drops it");
{
  const spaced = path.join(tmp, "spaced repo");
  execFileSync("git", ["init", "-q", spaced]);
  r = await call("edit", { path: path.join(tmp, "spaced\u00A0repo", "x") }, outside);
  note(r.blocked, "a path with a Unicode space is also checked with a plain one, in case pi reads it so");
}
r = await call("write", { path: path.join(outside, "x") });
note(!r.blocked, "a write to a path in no repo is allowed, whatever the cwd");
r = await bash("cp a b", outside);
note(r.blocked, "write-class bash outside any repo is checked against the FLEET_SESSION_REPO pin");
await withEnv({ FLEET_SESSION_REPO: null }, async () => {
  r = await bash("cp a b", outside);
  note(!r.blocked, "write-class bash outside any repo, with no pin, is allowed");
});
await withEnv({ PATH: "/nonexistent-bin", FLEET_GOVERNANCE_PYTHON:
  execFileSync(PYTHON, ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).trim() },
async () => {
  r = await call("write", { path: path.join(repo, "nested", "file.txt") }, outside);
  note(r.blocked && r.reason.includes("GOVERNANCE LOCK REQUIRED"),
       "with git absent from PATH, a repo is STILL found");
});

// ── 7. a push the closed cycle already reviewed ─────────────────────────────
{
  const proj = path.join(tmp, "pushed");
  const git = (...args) => execFileSync("git", ["-C", proj, "-c", "user.name=t", "-c", "user.email=t@t",
    "-c", "commit.gpgsign=false", "-c", `core.hooksPath=${path.join(tmp, "no-hooks")}`, ...args],
    { encoding: "utf8" }).trim();
  fs.mkdirSync(proj);
  git("init", "-q", "-b", "main");
  git("commit", "-q", "--allow-empty", "-m", "base");
  const base = git("rev-parse", "HEAD");
  git("update-ref", "refs/remotes/origin/main", base);
  git("commit", "-q", "--allow-empty", "-m", "reviewed");
  const tip = git("rev-parse", "HEAD");
  r = await bash("git push", proj);
  note(r.blocked, "NO lock, no review receipt => a lone git push is BLOCKED");
  fs.writeFileSync(path.join(process.env.FLEET_GOVERNANCE_STATE_DIR, `.reviewed-pushed-${tip}.json`),
    JSON.stringify({ verdict: "CLEAN", tip_sha: tip, base_sha: base }));
  r = await bash("git push", proj);
  note(!r.blocked, "NO lock, a CLEAN receipt covers the range => a lone git push is ALLOWED");
  r = await bash("git push --force", proj);
  note(r.blocked, "the receipt covers a lone push only: git push --force is still BLOCKED");
}

// ── 8. no verdict => BLOCK, except the two recovery literals ────────────────
const updater = [
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh",
  "~/steadfaste-fleet/ops/scripts/fleet-update.sh --status",
];
const notUpdater = [
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh | tail -5",
  "bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh && rm x",
  "bash ~/other/ops/scripts/fleet-update.sh",
];
setLock("allowed"); // a lock would cover the repo: only the failure can block
for (const [what, env, says] of [
  ["the gate exits 2", { FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "exit2" }, "the gate broke like this"],
  ["the gate prints garbage", { FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "garbage" }, "GOVERNANCE UNAVAILABLE"],
  ["the gate prints nothing", { FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "silent" }, "GOVERNANCE UNAVAILABLE"],
  ["the gate returns an unknown decision", { FLEET_WRITE_GATE_CLI: fakeCore, GOV_FAKE_CORE: "undecided" }, "no decision"],
  ["the gate is missing", { FLEET_WRITE_GATE_CLI: path.join(tmp, "no-gate.py") }, "the gate exited"],
  ["the interpreter is missing", { FLEET_GOVERNANCE_PYTHON: path.join(tmp, "no-python") }, "ENOENT"],
  ["the classifier is missing", { FLEET_CLASSIFY_CLI: path.join(tmp, "no-cli.py") }, null],
  ["the classifier fails", { GOV_STUB_CLASSIFY: "rc3" }, null],
  ["the classifier prints garbage", { GOV_STUB_CLASSIFY: "garbage" }, null],
]) {
  await withEnv(env, async () => {
    // A file write needs no classifier, so only a broken gate stops it.
    if (says) {
      r = await call("write", { path: inRepo });
      note(r.blocked && r.reason.includes(says) && r.reason.includes("fleet-update.sh"),
           `${what} => write BLOCKED, with the cause and the operator's remedy`);
    }
    r = await bash("ls");
    note(r.blocked && r.reason.includes(says ?? "WRITE-CLASSIFICATION UNAVAILABLE"),
         `${what} => bash BLOCKED, reads included`);
    const open = [];
    for (const cmd of [...updater, beginChange("/tmp/project-a")]) {
      if (!(await bash(cmd)).blocked) open.push(cmd);
    }
    note(open.length === 3, `${what} => fleet-update.sh and begin_change still run`);
    const leaked = [];
    for (const cmd of [...notUpdater, ...notBootstrap]) {
      if (!(await bash(cmd)).blocked) leaked.push(cmd);
    }
    if (!(await call("powershell", { command: updater[0] })).blocked) leaked.push("powershell");
    note(leaked.length === 0, `${what} => nothing near those literals runs (ran: ${leaked.join(", ") || "none"})`);
  });
}
setLock("unavailable");
r = await call("write", { path: inRepo });
note(r.blocked && r.reason.includes("GOVERNANCE UNAVAILABLE"),
     "governance UNAVAILABLE => write BLOCKED (fail CLOSED, never fail open)");
setLock("allowed");
await withEnv({ FLEET_GOVERNANCE_CLI: path.join(tmp, "no-lock-cli.py") }, async () => {
  r = await call("write", { path: inRepo });
  note(r.blocked, "governance CLI missing => write BLOCKED (fail CLOSED, not a silent pass)");
});
setClassify("db");
r = await bash(updater[0]);
note(r.blocked, "a refusal the gate DID decide is final: the recovery literals do not override it");
setClassify("write");
for (const [what, tool, input, cwd] of [
  ["a shell call with no command", "bash", {}, repo],
  ["a write with no path", "write", { content: "x" }, repo],
  ["a malformed file URL", "write", { path: "file://%zz" }, repo],
  ["a session with no absolute cwd", "write", { path: inRepo }, ""],
]) {
  r = await call(tool, input, cwd);
  note(r.blocked && !r.reason.includes("the handler threw"), `${what} => BLOCKED`);
}

const hang = await hangResult;
note(hang.blocked && hang.reason.includes(`no verdict in ${LIMIT_MS / 1000} s`) && hang.ms < LIMIT_MS + 15_000,
     `the gate hangs => write BLOCKED at the extension's own limit (${(hang.ms / 1000).toFixed(1)} s)`);
let survivor = true;
if (fs.existsSync(hangPid)) {
  await new Promise((resolve) => setTimeout(resolve, 200));
  try { process.kill(Number(fs.readFileSync(hangPid, "utf8")), 0); } catch { survivor = false; }
}
note(!survivor, "the hung gate's own children are killed with it");

// ── 9. through pi's own extension runner: the real load, dispatch and ctx ───
const piIndex = path.resolve(path.dirname(jitiPath), "../..", "@earendil-works/pi-coding-agent/dist/index.js");
const piApi = fs.existsSync(piIndex) ? await import(pathToFileURL(piIndex)) : {};
if (piApi.ExtensionRunner && piApi.discoverAndLoadExtensions) {
  const loaded = await piApi.discoverAndLoadExtensions([EXT], outside, path.join(tmp, "agent-dir"));
  note(loaded.errors.length === 0 && loaded.extensions.length === 1,
       `pi's own loader loads the extension ${JSON.stringify(loaded.errors)}`);
  const runner = new piApi.ExtensionRunner(loaded.extensions, loaded.runtime, repo, {}, {});
  const emit = (input) => runner.emitToolCall({ type: "tool_call", toolCallId: "t", toolName: "write", input });
  setLock("refused");
  let res = await emit({ path: "x.txt" });
  note(res?.block === true && res.reason.includes(`Repo: ${repo}\n`),
       "pi's runner: an uncovered write is blocked, its relative path taken from the session's cwd");
  setLock("allowed");
  res = await emit({ path: "x.txt" });
  note(!res?.block, "pi's runner: a covered write runs");
} else {
  console.log("NOT RUN: this pi exports no ExtensionRunner — the dispatch check is skipped");
}

// ── 10. diagnostics ─────────────────────────────────────────────────────────
const log = fs.existsSync(process.env.FLEET_GOVERNANCE_LOG)
  ? fs.readFileSync(process.env.FLEET_GOVERNANCE_LOG, "utf8") : "";
note(["GOV_VERDICT", "GOV_UNAVAILABLE", "GOV_RECOVERY", "GOV_BOOTSTRAP"].every((t) => log.includes(t)),
     "verdicts, failures and both recovery lanes are written to the log file");

// ── cleanup + verdict ──────────────────────────────────────────────────────
/** Remove the fixtures and, if any check failed, say which and exit 1. */
function finish() {
  // A run that stops early leaves the hung gate waiting on this child: end it.
  try {
    const pid = Number(fs.readFileSync(hangPid, "utf8"));
    if (pid > 1) process.kill(pid, "SIGKILL");   // an empty file reads as 0, which is our own process group
  } catch { /* never started, or already gone */ }
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* best effort */ }
  console.log("");
  if (!failures.length) return;
  console.error(`❌ GOVERNANCE GATE BROKEN — ${failures.length} check(s) failed:`);
  for (const f of failures) console.error(`   - ${f}`);
  process.exit(1);
}
finish();
console.log("✅ GOVERNANCE GATE OK — pi's native write tools are gated on the shared implementation.");
