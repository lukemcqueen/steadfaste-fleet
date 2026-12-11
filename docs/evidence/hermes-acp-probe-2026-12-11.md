# Hermes CLI and protocol probes, 2026-12-11 (hermes-agent 0.23.2, macOS)

Real turns on one host, in a scratch directory. Session ids omitted.

| What was run | Observed |
|---|---|
| `hermes chat -Q --continue <name> --create-if-missing`, two turns through `CommandBackend` | second turn recalled the word from the first |
| same, adding `-m <model>` to a session with history | exit 2, "Resume retains gateway session policy; ... -m/--model differs" |
| `hermes acp`: `session/new`, a prompt that reads a file | `tool_call` and `tool_call_update` updates, then the answer |
| new process, `session/resume` | history replayed as updates before the response; the next prompt recalled the word |
| prompt `/compress`, `/model`, `/context` | answered as commands |
| `session/set_model` to an `openrouter:` id, then a new process | `/model` reports the new model |
| `session/set_model` to a `nous:` id | error `model_resolution_failed`; model unchanged |
| `session/cancel` during a prompt | `stopReason: cancelled`; the started command did not complete |
| `session/resume` of an unknown id | error with details `not_found` |
| `/compress` on a short session, same process | "No changes from compression" |
| `/compress` on a 24-message session after `session/resume` or `session/load` | error `request_failed`; Hermes log: "Compression parent already ended"; the session row reads `acp_disconnect` |
| `hermes_control.py turn --model openrouter:anthropic/claude-haiku-5.5 /model`, then `--model default` | reports the new model, then the starting one |

