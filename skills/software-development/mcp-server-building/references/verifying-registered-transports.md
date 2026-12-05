# Verifying a REGISTERED transport — "registered" is not "works"

A harness registration (a `hermes mcp add` entry, a `codex mcp add` entry, an
opencode/hermes config row) proves only that a CONFIG ENTRY EXISTS. It says nothing
about whether the server starts, exposes tools, or answers — and a config entry with a
stale interpreter path, a missing dependency or a wrong argument list reads identically
to a working one until something calls it. Drive the transport yourself.

## The probe

```python
import asyncio, os
from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

# Build these from the REGISTRATION you are checking, not from the source tree:
params = StdioServerParameters(
    command=row["transport"]["command"],
    args=row["transport"].get("args") or [],
    env={**os.environ, **(row["transport"].get("env") or {})},  # inherit, then overlay
    cwd=row["transport"].get("cwd"),
)

async def probe():
    with open(os.devnull, "w") as errlog:          # keep server stderr out of stdout
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=25)
                tools = await asyncio.wait_for(session.list_tools(), timeout=25)
                result = await asyncio.wait_for(
                    session.call_tool(tools.tools[0].name, {}), timeout=25)
                return [t.name for t in tools.tools], result
```

Three things this buys that nothing else does:

- **It needs no harness CLI.** The registered command is a local interpreter plus a
  script, so the check runs on a host where the harness is absent or broken — which is
  exactly the host whose registration you cannot otherwise test. Prefer a READ-ONLY tool
  for the call step (`config_show`, a peer-card read) so the probe has no side effects.
- **`initialize` + `list_tools` is the floor, not the goal.** An empty tool list, or a
  server that initializes then dies on the first call, passes a config-only check. Assert
  a NON-EMPTY list and that one real call returns content.
- **Assert the transport shape too**, not just reachability: `type == "stdio"`, the
  command is the interpreter you expect, and the args carry the role/flag suffixes the
  registration claims. A wrong suffix is invisible in a `list --json` diff-by-eye.

## `env` must inherit, and the probe must unwrap `ExceptionGroup`

- **Pass `{**os.environ, **registered_env}`, never the registered env alone.** The
  registered map is usually just `AGENT_NAME`; handing the child ONLY that starts it with
  no PATH, no HOME and no locale, so it dies for reasons that have nothing to do with the
  registration.
- **Every exception raised inside the `stdio_client` / `ClientSession` context arrives as
  a bare `ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)`.** The real
  cause — an `AttributeError`, a `FileNotFoundError`, a server traceback — is one or more
  levels down in `exc.exceptions`. **Unwrap it before concluding anything about the
  server**, because the flattened message reads as a server failure when it is usually a
  bug in your probe:

  ```python
  def unwrap(exc, depth=0):
      out = ["  " * depth + f"{type(exc).__name__}: {exc}"]
      for sub in getattr(exc, "exceptions", []) or []:
          out.extend(unwrap(sub, depth + 1))
      return out
  ```

- **`isError` vs `is_error` differs by SIDE and by SDK version — probe, do not assume.**
  The SERVER constructs `CallToolResult(..., isError=...)` (camelCase, see the SKILL.md
  §9 table), while the client-side result object in the installed SDK may expose only
  `is_error`. Reading `.isError` off a client result raises `AttributeError` — inside the
  TaskGroup, so it surfaces as the opaque group above and the probe reports every server
  as failed. Read it defensively:

  ```python
  err = getattr(result, "isError", None)
  if err is None:
      err = getattr(result, "is_error", None)
  ```

  This is the general shape of the rule, and it is worth the two lines: **a probe that
  reports 0/N must be suspected before the N.** A failing check can be testing the wrong
  thing, and a probe bug that mimics total failure is the most expensive kind because the
  natural next move is to go debug working servers.

## Reporting the result

- **A tool-level error is not a transport failure.** A call can return cleanly with
  `isError` set (the server answered, the operation failed). Count the two separately —
  `N/M calls returned, K reported a tool-level error` — and exit non-zero on either. A
  summary that folds `isError=True` into "returned" reports a broken operation as a pass.
- **A scratch identity cannot answer identity-scoped calls.** Registering with a
  throwaway `AGENT_NAME` gives the child no database role, so DB-backed tools fail for
  reasons unrelated to the wiring. Probe identity-scoped tools against the host's REAL
  registration, and say which identity each section of your evidence used.
