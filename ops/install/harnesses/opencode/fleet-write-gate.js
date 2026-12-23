// fleet-write-gate: no agent write in a repo without a live governance lock, for OpenCode 1.x,
// OpenCode 2.x AND Kilo. One source: install-opencode-governance.sh [opencode|kilo] copies this
// file into <config>/opencode/plugin/ (read by both OpenCode lines) or <config>/kilo/plugin/.
//
// A translator only. It turns a native tool call into the normalized event of the shared gate,
// ~/.steadfaste-fleet/scripts/lib/write-gate.py (contract, decision order and limits in its
// docstring), runs it, and throws its refusal. Every decision and remedy is the gate's.
//
// Verified by execution on opencode 1.15.10 and 2.5.1 and on kilo 7.8.32
// (docs/evidence/write-gate-opencode-kilo-probe-2026-12-23.txt):
//   - The hook ("tool.execute.before"; "execute.before" in 2.x) is awaited before every model tool
//     call, a subagent's included. A throw blocks that call and its text reaches the model. A hook
//     that hangs keeps the tool from running, so the bound on the gate is set here.
//   - A plugin that fails to LOAD is skipped and the tools run UNGATED. Hence: node builtins only,
//     nothing in the setup functions that can throw, and the default export alone (1.x and Kilo
//     read its `server`, 2.x its `setup`; each ignores the other).
//
// Not covered: a load failure, `--pure` (1.x, Kilo) or a config that disables the plugin (2.x);
// MCP and custom tools (they pass, so opening a lock over MCP is never blocked); another plugin
// that rewrites the arguments after this one; the later runs of a 2.x shell automation, which is
// judged once, when it is created.
import { spawn } from "node:child_process"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

const FLEET = path.join(os.homedir(), ".steadfaste-fleet")
const CORE = path.join(FLEET, "scripts", "lib", "write-gate.py")
// Above the gate's own 20 s worst case.
const CORE_TIMEOUT_MS = 30_000

// Where the hosts differ: the path argument of write and edit, and whether a leading `~` is the
// home directory or a literal name.
const V1 = { file: "filePath", expand: (p) => p }
const V2 = {
  file: "path",
  expand: (p) => (p === "~" || p.startsWith("~/") ? os.homedir() + p.slice(1) : p),
}

// A superset of the host's header match: a content line that looks like a header only adds a path
// to check, while a missed header would be a missed file.
const PATCH_PATH = /^\s*\*\*\*\s*(?:Add File|Update File|Delete File|Move to)\s*:(.*)$/s

function patchPaths(patch) {
  return String(patch).split("\n").flatMap((line) => PATCH_PATH.exec(line)?.[1].trim() ?? [])
}

// The normalized event, or null for a tool that writes no file and runs no command.
function toEvent(tool, args, directory, host) {
  // The host resolves both `workdir` and file paths against the session directory.
  const at = (p) => (typeof p === "string" && p ? path.resolve(directory, host.expand(p)) : p)
  const cwd = at(args.workdir) || directory
  const shell = () => ({ kind: "shell", command: args.command, cwd })
  const write = (paths) => ({ kind: "write", paths: paths.map(at), cwd: directory })
  switch (tool) {
    case "bash":
    case "shell": // 2.x
      return shell()
    case "write":
    case "edit":
      return write([args[host.file]])
    case "apply_patch":
    case "patch": // 2.x
      return write(patchPaths(args.patchText))
    case "background_process": // kilo
      if (["list", "status", "logs", "stop"].includes(args.action)) return null
      // `restart` names a process, not its command, so it is gated as a write to its directory.
      return args.command ? shell() : write([cwd])
    // 2.x Code Mode tools: `_` when called from `execute`, `.` when the model calls them directly.
    case "automation_create":
    case "automation.create":
      // Only a shell action fires without a hook; the tool calls of the others are hooked then.
      if (args.action?.type !== "shell") return null
      return { kind: "shell", command: args.action.command, cwd: directory }
    case "opencode_worktree_create":
    case "opencode.worktree_create":
      return { kind: "shell", command: "git worktree add", cwd: directory }
    case "opencode_worktree_remove":
    case "opencode.worktree_remove":
      return write([args.directory])
    case "generate_image":
    case "generate_video":
      return args.path ? write([args.path]) : null // the default is the session's temp folder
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

// Returns when the tool may run, throws the refusal when it may not.
async function gate(tool, args, directory, host) {
  let refusal
  try {
    if (typeof tool !== "string") throw new Error("the call has no tool name")
    if (!path.isAbsolute(directory)) throw new Error("the session has no absolute directory")
    const event = toEvent(tool, args ?? {}, directory, host)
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
}

export default {
  id: "fleet-write-gate",
  // OpenCode 1.x and Kilo.
  server: async (ctx) => ({
    "tool.execute.before": (input, output) => gate(input?.tool, output?.args, ctx?.directory, V1),
  }),
  // OpenCode 2.x, which calls this once per session directory.
  setup: async (ctx) => {
    await ctx.tool.hook("execute.before", (event) =>
      gate(event?.tool, event?.input, ctx.location?.directory, V2))
  },
}
