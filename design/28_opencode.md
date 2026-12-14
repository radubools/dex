# 28 · OpenCode: tasks on the OpenCode Go subscription

The third subscription dex runs tasks on, after Claude's and Google's
(design/27): **OpenCode Go**, through the OpenCode CLI (`opencode`, 2.2),
signed in with the operator's OpenCode account. Only the Go plan's models
(provider `opencode-go`) are offered: OpenCode's pay-as-you-go Zen models and
every provider reached with an API key are not, and every `*_API_KEY` variable
is removed from the environment `opencode` runs in.

## Choosing it

Settings pick a provider first (Claude, Gemini, OpenCode), then one of its
models. OpenCode's are the Go plan's, read from `opencode api --standalone GET
/api/model` at most every ten minutes, with Qwen3.8 Flash first
(`opencode.PREFERRED`). Their ids carry a prefix, `oc:<model>`. As for
Antigravity, only tasks run on it: planning, routing, design turns and
surveys stay on Claude (`api._planning_model`, `TaskRunner._client`), and no
Claude usage window holds its work (`usage.counts_for`).

dex's effort picks the model's variant (`opencode.variant`): the same one,
else the nearest below, so `high` on Qwen3.8 Flash runs `#medium`.

## How a run works

`opencode.OpencodeClient` has `ClaudeSDKClient`'s interface. A run is one

    opencode acp

process in the task's directory (and `PWD`, which is what OpenCode reads): the
Agent Client Protocol, JSON-RPC over stdio, the same kind of protocol as
Codex's app-server (design/29). (Until 2026-12-08 each turn was a separate
`opencode run --format json`.) The run:

1. `initialize`;
2. `session/new` with the task's directory and dex's MCP servers, or
   `session/load` with the task's `ses_…` id to resume it (its history comes
   back as updates first, and is not shown again);
3. `session/set_config_option`: `model` (`opencode-go/<model>`, or
   `local/<id>`), `effort` (the model's variant for dex's effort) and `mode`
   (dex's agent, `dex-task`);
4. one `session/prompt` per turn. dex's appended system prompt goes in front
   of the first message;
5. `session/cancel` for an interrupt: the turn ends `cancelled`, the process
   and the session stay.

Its updates become Claude SDK messages:

| ACP update | dex |
|---|---|
| `agent_message_chunk` | text, streamed as it arrives |
| `agent_thought_chunk` | thinking, streamed as it arrives |
| `tool_call` / `tool_call_update` | the call's outcome when it completes or fails (the call itself is shown by the gate, as it starts) |
| the `session/prompt` result | the turn's tokens, as a usage message, and its stop reason |

A local model's text and thinking are streamed by the bridge's relay instead
(with the proxy's machine readings), so ACP's chunks of them are not shown twice.

A task continued on another agent than the one that kept its session (a
Claude task asked for a change while OpenCode is the model, say) cannot resume
it: OpenCode only takes its own `ses_…` ids. `TaskRunner._resumable` tells
the three apart (OpenCode's prefix, Antigravity's conversations on disk,
Claude the rest), and such a task starts a fresh session with the whole brief,
told that its earlier work is in the directory.

A run whose dex server went away (a reload) has nobody to answer its gate:
at its next tool call the plugin finds nothing listening and ends the run
(Antigravity's hook does the same), so it cannot go on working beside the
session dex resumes. A turn that hears nothing at all for 150 seconds (900
for a local model) is started once more, on a new process that loads the
session.

OpenCode also asks the client before a call (`session/request_permission`)
when its agent says to. dex's agent allows everything, so the gate stays the
one that decides; a request that comes anyway is allowed if the gate allowed
that call, and put to the gate otherwise. The gate, not ACP, is what decides,
because only the gate can give the model dex's reason for a refusal and run a
call as dex rewrote it (an ideation run's confined commands, or any other
field of the policy's `updated_input`).

## Permissions

dex's own config directory, `~/.dex/opencode` (`OPENCODE_CONFIG_DIR`, so the
operator's config is never read by a dex session), holds:

- `modes/dex-task.md`, a primary agent with OpenCode's approval open (nobody
  could answer it) and `question`, `subagent`, `skill` and `browser` denied;
- `plugins/dex-gate.js` (`tools/opencode_gate.js`), whose `execute.before`
  hook posts every call to the task on 127.0.0.1 at a random port and path
  (`DEX_OC_GATE`). The task puts it to the policy as the Claude tool it
  amounts to (`shell` Bash, `write` Write, `edit` Edit, `read` Read, `glob`,
  `grep`, `webfetch`, `websearch`, `<server>_<tool>` `mcp__<server>__<tool>`).
  A deny's reason reaches the model as the tool's error; a call the policy
  rewrote runs as the policy rewrote it, whatever tool it is (the hook swaps in
  the rewritten input, translated back into the tool's own arguments — an
  ideation run's confined command, a changed field, an added one); a rewrite
  with no field OpenCode's tool has nowhere to put is denied rather than run
  unchanged; a gate that cannot reach dex denies.

`patch` is refused with a pointer to `edit` and `write`: it changes many files
in one call, which the policy judges one at a time, and its permission is
`edit`'s, so it cannot be turned off alone. OpenCode's code tool, `execute`,
runs unasked: it is how the model calls MCP tools, and each call it makes
comes to the gate itself, shown in the panel under its own name.

## dex's tools

The same in-process MCP servers a Claude run gets, served over streamable
HTTP on the task's loopback port (`antigravity.Bridge`) and named to OpenCode
in `session/new` and `session/load`, so they are connected before the
session's first step. (Named in the inline config, they connected a moment
after a run started, and a first step often listed none of them.)

## Usage and cost

ACP reports a turn's tokens with the `session/prompt` result (input, output,
thinking, cache reads and writes), counted once per turn. OpenCode prices a
Go call at nothing, but the plan counts its limits in dollars at each model's
list rates, cache included and tiered by prompt length; dex prices the turn at
those rates (`opencode.rates`, `pricing.estimate`), which is the task's cost.
A turn's result carries no total, so that estimate stands. Tokens are per
turn rather than per model call, so throughput is measured over the turn.

## Signing in

Once per machine: `brew install opencode`, then `opencode auth login` with an
account that has Go. A model is offered as runnable once OpenCode lists the
plan's models.

## Improvement opportunities

- **No one-liners.** OpenCode 2.2's tools take no description and title each
  call with its tool's name, so the panel words every step from its
  arguments; the model's reasoning, shown per step, is the closest it says.
- **Thinking tokens read zero** on the Go models tried: the provider does not
  report them, though their reasoning text arrives.
- **Starts sometimes stall.** A few OpenCode starts hung before their server
  answered, printing nothing, right after the gate's file changed; it could
  not be reproduced later. `install` loads the config after a change
  (`_warm`) and a silent turn is restarted once (`STARTUP_TIMEOUT_S`).
- **Calls from one code-tool run share its output.** When the model calls
  two of dex's tools in one `execute`, OpenCode reports one result for both,
  and each step shows it.
- **An orphaned run works until its next tool call**, text and reasoning
  included, before it finds dex gone.
- **Only connection failures are retried.** For every provider, the runner
  (`CONNECTION_ERROR`, `_converse`) tries a turn that failed on the
  connection again on the same session, told to carry on, up to five times
  after 5, 10, 20, 40 and 80 seconds. Overloads and other provider errors
  still fail the task, and limits still pause it.
- **Its limits are not watched.** A Go limit fails the task rather than
  pausing it.
