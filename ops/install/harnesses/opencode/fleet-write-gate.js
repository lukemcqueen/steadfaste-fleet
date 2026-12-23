// fleet-write-gate: no agent write in a repo without a live governance lock, for OpenCode 1.x
// AND Kilo. One source: install-opencode-governance.sh [opencode|kilo] copies this file into
// <config>/opencode/plugin/ or <config>/kilo/plugin/.
//
// A translator only. It turns a native tool call into the normalized event of the shared gate,
// ~/.steadfaste-fleet/scripts/lib/write-gate.py (contract, decision order and limits in its
// docstring), runs it, and throws its refusal. Every decision and remedy is the gate's.
//
// Verified by execution on opencode 1.15.10 and kilo 7.8.32
// (docs/evidence/write-gate-opencode-kilo-probe-2026-12-23.txt):
//   - "tool.execute.before" is awaited before every model tool call, a subagent's included. A throw
//     blocks that call and its text reaches the model. There is no host timeout: a hook that
//     hangs keeps the tool from running, so the bound on the gate is set here.
//   - A plugin that fails to LOAD is skipped and the tools run UNGATED. Hence: node builtins only,
//     nothing in the setup function that can throw, and exactly one export (the host calls every
//     export as a plugin, and a non-function export fails the load).
//
// Not covered: a load failure or `--pure`; MCP and custom tools (they pass, so opening a lock over
// MCP is never blocked); another plugin that rewrites the arguments after this one;
// opencode 2.x, which has a different plugin API and does not load this file.
import { spawn } from "node:child_process"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

const FLEET = path.join(os.homedir(), ".steadfaste-fleet")
const CORE = path.join(FLEET, "scripts", "lib", "write-gate.py")
// Above the gate's own 20 s worst case.
const CORE_TIMEOUT_MS = 30_000

// A superset of the host's header match: a content line that looks like a header only adds a path
// to check, while a missed header would be a missed file.
const PATCH_PATH = /^\s*\*\*\*\s*(?:Add File|Update File|Delete File|Move to)\s*:(.*)$/s

function patchPaths(patch) {
  return String(patch).split("\n").flatMap((line) => PATCH_PATH.exec(line)?.[1].trim() ?? [])
}

// The normalized event, or null for a tool that writes no file and runs no command.
function toEvent(tool, args, directory) {
  // The host resolves both `workdir` and file paths against the session directory, `~` unexpanded.
  const at = (p) => (typeof p === "string" && p ? path.resolve(directory, p) : p)
  const cwd = at(args.workdir) || directory
  const shell = () => ({ kind: "shell", command: args.command, cwd })
  const write = (paths) => ({ kind: "write", paths: paths.map(at), cwd: directory })
  switch (tool) {
    case "bash":
      return shell()
    case "write":
    case "edit":
      return write([args.filePath])
    case "apply_patch":
      return write(patchPaths(args.patchText))
    case "background_process": // kilo
      if (["list", "status", "logs", "stop"].includes(args.action)) return null
      // `restart` names a process, not its command, so it is gated as a write to its directory.
      return args.command ? shell() : write([cwd])
    default:
      return null
  }
}

// The gate's refusal text, or null when it allows. Rejects when there is no verdict.
function askCore(event) {
  return new Promise((resolve, reject) => {
    const python = process.env.FLEET_GOVERNANCE_PYTHON || path.join(FLEET, "venv", "bin", "python3")
    // Its own process group, so a grandchild holding the pipe cannot outlive the bound.
    const child = spawn(python, [CORE], { detached: true, stdio: ["pipe", "pipe", "pipe"] })
    const out = []
    const err = []
    const timer = setTimeout(() => {
      try {
        process.kill(-child.pid, "SIGKILL")
      } catch {}
      reject(new Error(`the gate gave no verdict in ${CORE_TIMEOUT_MS / 1000} s`))
    }, CORE_TIMEOUT_MS)
    child.stdout.on("data", (chunk) => out.push(chunk))
    child.stderr.on("data", (chunk) => err.push(chunk))
    child.stdin.on("error", () => {}) // a gate that died early is reported by its exit code
    child.on("error", (error) => {
      clearTimeout(timer)
      reject(error)
    })
    child.on("close", (code) => {
      clearTimeout(timer)
      try {
        if (code !== 0) {
          throw new Error(`the gate exited ${code}: ${Buffer.concat(err).toString().trim().slice(-600)}`)
        }
        const text = Buffer.concat(out).toString()
        const verdict = JSON.parse(text)
        if (verdict?.decision === "allow") resolve(null)
        else if (verdict?.decision === "deny") resolve(String(verdict.message || verdict.reason || "write refused"))
        else throw new Error(`the gate returned no decision: ${text.trim().slice(0, 200)}`)
      } catch (error) {
        reject(error)
      }
    })
    child.stdin.end(JSON.stringify(event))
  })
}

export const FleetWriteGate = async (ctx) => ({
  "tool.execute.before": async (input, output) => {
    let refusal
    try {
      if (typeof input.tool !== "string") throw new Error("the call has no tool name")
      if (!path.isAbsolute(ctx.directory)) throw new Error("the session has no absolute directory")
      const event = toEvent(input.tool, output.args ?? {}, ctx.directory)
      if (event === null) return
      // <config>/<harness>/plugin/<this file>. Only a label in the gate's messages.
      const harness = path.basename(path.dirname(path.dirname(fileURLToPath(import.meta.url))))
      refusal = await askCore({ harness, ...event })
    } catch (error) {
      refusal =
        `GOVERNANCE UNAVAILABLE - the write-gate plugin failed closed: ${error?.message ?? error}\n` +
        "Ask the operator to run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh"
    }
    if (refusal !== null) throw new Error(refusal)
  },
})
