/**
 * fleet-governance.ts — no agent write in a repo without a live governance lock, for pi.
 *
 * A translator only. It turns pi's `tool_call` event into the normalized event of the shared gate,
 * ~/.steadfaste-fleet/scripts/lib/write-gate.py (contract, decision order and attribution in its
 * docstring), runs it, and blocks with its message. Every decision and remedy is the gate's; no
 * verdict (spawn error, non-zero exit, timeout, unreadable output) is a BLOCK.
 *
 *   bash, powershell -> a shell command, run in the session's cwd
 *   write, edit      -> a write to the path the tool will really open
 *   anything else    -> passes: read tools, and MCP/custom tools, so that opening a lock over MCP
 *                       is never blocked
 *
 * Two literals are recognised here, and only when the gate or its classifier cannot answer: the
 * sanctioned fleet-update.sh and an explicit begin_change. Without them a host with a broken gate
 * could not be repaired from pi.
 *
 * INSTALL (user scope): bash ~/steadfaste-fleet/ops/scripts/install/install-pi-integration.sh
 * ENV   FLEET_WRITE_GATE_CLI        the gate (default: the deployed write-gate.py)
 *       FLEET_GOVERNANCE_PYTHON     the interpreter (default: the fleet venv's)
 *       FLEET_GOVERNANCE_CLI        the loop-gov.py that begin_change must name
 *       FLEET_GOVERNANCE_LOG, FLEET_GOVERNANCE_LOG_MAX_BYTES, FLEET_GOVERNANCE_DEBUG=1 (echo to stderr)
 *       The gate reads its own variables (FLEET_SESSION_REPO, ...) from the same environment.
 * CHECK node ops/install/harnesses/pi/verify-governance-extension.mjs
 */

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const FLEET = path.join(os.homedir(), ".steadfaste-fleet");
// Above the gate's own 20 s worst case.
const GATE_TIMEOUT_MS = 30_000;

// ── diagnostics: the cortex log, never pi's stderr ──────────────────────────
// pi's stderr is its prompt area, so a stray line scribbles over what the user is typing.
const LOG_PATH = process.env.FLEET_GOVERNANCE_LOG ?? path.join(FLEET, "logs", "pi-governance.log");
const LOG_MAX_BYTES = Number(process.env.FLEET_GOVERNANCE_LOG_MAX_BYTES ?? 1_048_576);
const DEBUG = process.env.FLEET_GOVERNANCE_DEBUG === "1";

function appendBounded(message: string) {
  try {
    fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
    let size = 0;
    try {
      size = fs.statSync(LOG_PATH).size;
    } catch {
      size = 0;
    }
    if (size >= LOG_MAX_BYTES) {
      try {
        fs.renameSync(LOG_PATH, `${LOG_PATH}.1`);
      } catch {
        // keep appending rather than lose the line: rotation is housekeeping
      }
    }
    fs.appendFileSync(LOG_PATH, message, { mode: 0o600 });
  } catch {
    // a logging failure must never change what the gate does
  }
}

const note = (message: string) => {
  appendBounded(message);
  if (DEBUG) process.stderr.write(message);
};

// ── pi's event -> the gate's event ──────────────────────────────────────────

/** The file pi's write/edit will open: `~` and `~/`, then `file://`, then relative to the cwd. An
 *  unusable value is passed on as it is, for the gate to refuse. */
function targetPath(given: unknown, cwd: string): unknown {
  if (typeof given !== "string" || !given) return given;
  if (given === "~" || given.startsWith("~/")) return path.join(os.homedir(), given.slice(1));
  return path.resolve(cwd, given.startsWith("file://") ? fileURLToPath(given) : given);
}

const UNICODE_SPACES = /[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g;

/** Every file the given path may open. pi may drop a leading `@` and read a Unicode space as a
 *  plain one, so those spellings are checked too: an extra path can only add a repo to check. */
function targetPaths(given: unknown, cwd: string): unknown[] {
  if (typeof given !== "string" || !given) return [given];
  const spellings = new Set<string>();
  for (const one of [given, given.replace(/^@/, "")]) {
    if (one) spellings.add(one).add(one.replace(UNICODE_SPACES, " "));
  }
  return [...new Set([...spellings].map((one) => targetPath(one, cwd)))];
}

/** The normalized event, or null for a tool that runs no command and writes no file. */
function toGateEvent(toolName: string, input: any, cwd: unknown): object | null {
  const isShell = toolName === "bash" || toolName === "powershell";
  if (!isShell && toolName !== "write" && toolName !== "edit") return null;
  if (typeof cwd !== "string" || !path.isAbsolute(cwd)) {
    throw new Error("the session has no absolute working directory");
  }
  return isShell
    ? { harness: "pi", kind: "shell", command: input?.command, cwd }
    : { harness: "pi", kind: "write", paths: targetPaths(input?.path, cwd), cwd };
}

type Verdict = { decision: "allow" | "deny"; reason?: string; repo?: string | null; message?: string };

/** The gate's verdict. Rejects when there is none. */
function askGate(event: object): Promise<Verdict> {
  return new Promise((resolve, reject) => {
    const python = process.env.FLEET_GOVERNANCE_PYTHON || path.join(FLEET, "venv", "bin", "python3");
    const gate = process.env.FLEET_WRITE_GATE_CLI || path.join(FLEET, "scripts", "lib", "write-gate.py");
    // Its own process group, so a grandchild holding the pipe cannot outlive the bound.
    const child = spawn(python, [gate], { detached: true, stdio: ["pipe", "pipe", "pipe"] });
    const out: Buffer[] = [];
    const err: Buffer[] = [];
    const timer = setTimeout(() => {
      try {
        process.kill(-child.pid!, "SIGKILL");
      } catch {
        // already gone
      }
      reject(new Error(`the gate gave no verdict in ${GATE_TIMEOUT_MS / 1000} s`));
    }, GATE_TIMEOUT_MS);
    child.stdout.on("data", (chunk) => out.push(chunk));
    child.stderr.on("data", (chunk) => err.push(chunk));
    child.stdin.on("error", () => {}); // a gate that died early is reported by its exit code
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      try {
        if (code !== 0) {
          throw new Error(`the gate exited ${code}: ${Buffer.concat(err).toString().trim().slice(-600)}`);
        }
        const text = Buffer.concat(out).toString();
        const verdict = JSON.parse(text);
        if (verdict?.decision !== "allow" && verdict?.decision !== "deny") {
          throw new Error(`the gate returned no decision: ${text.trim().slice(0, 200)}`);
        }
        resolve(verdict);
      } catch (error) {
        reject(error);
      }
    });
    child.stdin.end(JSON.stringify(event));
  });
}

// ── the recovery literals ───────────────────────────────────────────────────

const SANCTIONED_FLEET_UPDATE_RE = new RegExp(
  "^\\s*(?:bash\\s+)?(?:~|" + (process.env.HOME ?? "~") +
  ")/steadfaste-fleet/ops/scripts/fleet-update\\.sh" +
  "(?:\\s+(?:--dry-run|--status|--delta|--clean-stale))*\\s*$",
);

/** The fleet updater alone: no other script, sudo, chaining, redirect or pipe. */
function isSanctionedFleetUpdate(command: unknown): boolean {
  if (typeof command !== "string") return false;
  const cmd = command.trim();
  if (/[<>`]|\$\(|\|\||\n/.test(cmd) || cmd.includes("&")) return false;
  return SANCTIONED_FLEET_UPDATE_RE.test(cmd);
}

/** The generic CLI's begin_change alone, with a JSON payload naming an absolute repo_path. No word
 *  may hold a shell expansion: this runs when nothing else is checking the command. */
function isExplicitBeginChange(command: unknown): boolean {
  if (typeof command !== "string") return false;
  const match = command.trim().match(
    /^(?:python3?\s+)?([^\s;&|<>$`()]+)\s+(?:--repo\s+[^\s;&|<>$`()]+\s+)?begin_change\s+'(\{[^']*\})'$/,
  );
  if (!match) return false;
  const cli = process.env.FLEET_GOVERNANCE_CLI ?? path.join(FLEET, "scripts", "loop-gov.py");
  const named = match[1].replace(/^~(?=\/|$)/, process.env.HOME ?? "~");
  if (path.resolve(named) !== path.resolve(cli)) return false;
  try {
    const payload = JSON.parse(match[2]);
    return typeof payload?.repo_path === "string" && path.isAbsolute(payload.repo_path.trim());
  } catch {
    return false;
  }
}

export default function (pi: any) {
  pi.on("tool_call", async (event: any, ctx: any) => {
    const tool = String(event?.toolName ?? "");
    let refusal: string;
    try {
      const gateEvent = toGateEvent(tool, event?.input, ctx?.cwd);
      if (gateEvent === null) return;
      const verdict = await askGate(gateEvent);
      note(`GOV_VERDICT tool=${tool} decision=${verdict.decision} reason=${verdict.reason} repo=${verdict.repo}\n`);
      if (verdict.decision === "allow") return;
      refusal = String(verdict.message || verdict.reason || "write refused");
      if (verdict.reason !== "classify-unavailable") return { block: true, reason: refusal };
    } catch (error: any) {
      note(`GOV_UNAVAILABLE tool=${tool} error=${error?.message ?? error}\n`);
      refusal =
        `GOVERNANCE UNAVAILABLE - the pi write gate failed closed: ${error?.message ?? error}\n` +
        "Ask the operator to run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh";
    }
    if (tool === "bash" && isExplicitBeginChange(event?.input?.command)) {
      note("GOV_BOOTSTRAP gate unavailable, explicit begin_change\n");
      return;
    }
    if (tool === "bash" && isSanctionedFleetUpdate(event?.input?.command)) {
      note("GOV_RECOVERY gate unavailable, sanctioned fleet-update\n");
      return;
    }
    return { block: true, reason: refusal };
  });
}
