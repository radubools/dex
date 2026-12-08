# Harness improvements

A review of where dex rebuilds things that the Claude Agent SDK and OpenCode
already provide, written 2026-12-08. It was checked against `claude-agent-sdk`
0.2.163 (in `.venv`) and `opencode` v2.4.5.

**Status (2026-12-08).** Items 1–3, the OpenCode move to ACP and steps 1–3 of
"Waiting for work and polling it" are done (see `CHANGELOG.md`). Item 4
(budgets, checkpointing, retries) is not, nor is step 4 of the waiting section
(MCP tasks, still behind a flag in the CLI).
Differences from the plan: dex's gate plugin stays the decider for OpenCode,
because an ACP permission reply can neither give the model dex's reason nor
rewrite a command; the `Stop` hook is not used (the CLI reports a blocking
Stop hook as an error, and dex's own end-of-turn delivery works for every
harness); designer's `draft` turned out to be unused, so it only got `tools=[]`.

**Summary.** The harnesses are not too barebones. Most of dex's custom layer
exists because one runner drives four harnesses (Claude, OpenCode, Codex and
Antigravity), unattended, under a single policy. That layer is listed under
"Keep" at the end. Two areas are worth changing:

- **Claude.** Three workarounds predate SDK features that now do the same job.
- **OpenCode.** The adapter uses `opencode run`, one process per turn, which is
  OpenCode's weakest interface. Several of the adapter's workarounds come from
  that choice.

Every change below touches `src/dex`, so it reloads the running server once.
Make it in a worktree and merge once, as power tasks do. Each finished item
gets its own `CHANGELOG.md` entry.

---

## Claude Agent SDK

### 1. Replace `NO_TOOLS` with `tools=[]`

**Now.** Tool-less one-shot calls set `allowed_tools=[]` and
`disallowed_tools=NO_TOOLS`. `NO_TOOLS` is a hand-kept list of built-in tool
names. The comment beside it says it goes stale whenever the CLI adds a tool,
and it already has: it doesn't list `Agent`, `AskUserQuestion`,
`ExitPlanMode`, `EnterPlanMode` or any newer tools. A planner call can still
reach those tools and spend its only turn on one.

**Built-in.** `ClaudeAgentOptions.tools` sets the base set of built-in tools,
and the SDK writes `--tools ""` when it is an empty list. Unlike
`allowed_tools=[]`, an empty `tools` list really means no tools.

```python
options = ClaudeAgentOptions(
    tools=[],                 # no built-in tools at all
    max_turns=1,
    permission_mode="dontAsk",
    setting_sources=[],
    ...
)
```

**Files**
- `src/dex/permissions.py`: delete `NO_TOOLS` and its comment.
- `src/dex/planner.py`, `src/dex/router.py`, `src/dex/designer.py`,
  `src/dex/usage.py`: drop the `NO_TOOLS` import, `allowed_tools=[]` and
  `disallowed_tools=NO_TOOLS`, and pass `tools=[]` instead.
- `tests/test_planner.py`: assert `options.tools == []` instead of the
  disallowed list.
- Add a test that builds the CLI command for one of these calls (the SDK's
  `SubprocessCLITransport._build_command`) and checks it contains
  `--tools ""`. If the SDK ever changes how it handles an empty list, that test
  fails, rather than a planner call quietly getting tools again.

### 2. Get structured output with `output_format` instead of scraping JSON

**Now.** The planner, router and surveyor ask for JSON in the prompt, then look
for it in the reply: a fenced block, or the first `{` to the last `}`, tried in
turn. The designer separates its summary from its drafted guide by convention.
A reply in the wrong shape is a failed call.

**Built-in.** `output_format={"type": "json_schema", "schema": {...}}`. The CLI
asks the model for output that matches the schema, and the final
`ResultMessage` carries it in `structured_output`, already parsed. It also
works on agentic runs with tools, so the survey can use it at the end of its
run.

```python
options = ClaudeAgentOptions(
    tools=[],
    output_format={"type": "json_schema", "schema": PLAN_SCHEMA},
    ...
)
async for msg in query(prompt=prompt, options=options):
    if isinstance(msg, ResultMessage):
        plan = msg.structured_output      # dict matching PLAN_SCHEMA
```

A turn that produces structured output can take more than one model step, so
check that `max_turns=1` still lets it finish. Raise it to 2 if not.

**Files**
- `src/dex/planner.py`: define the plan's schema. Its fields are what
  `to_json` and the parser read today. Take `structured_output`, and keep the
  current parser only as a fallback for a model that returns none.
- `src/dex/router.py`: a schema for the route decision, replacing the regex
  search for `{…}`.
- `src/dex/surveyor.py`: a schema for `Survey` and its `Segment`s, replacing
  `_candidates`. Pass the schema from the survey's options in
  `src/dex/runner.py`.
- `src/dex/designer.py`: `{summary, guide, changed}` as a schema, replacing
  the convention that separates the two.
- `tests/test_planner.py` (and the router, survey and designer tests): feed a
  `ResultMessage` with `structured_output` set.

**Limit.** This only applies when these calls run on Claude. If a planner model
is ever an `oc:`, `codex:` or `agy:` model, keep the parser there.

### 3. Deliver notes and park turns with hooks, not refused tool calls

**Now.** `_with_diffs` wraps the permission callback and does three jobs in it:

- **Follow-up notes.** When a note is waiting, the agent's next tool call is
  refused, and the refusal message carries the note (`note_between_steps`).
- **Parking.** After `wait_for_tasks`, every further call is refused with "end
  your turn". If the agent keeps going anyway, `_converse` interrupts the
  client.
- **Diffs.** It builds the diff for a file write before the write happens.

The first two cost a tool call each time, and tell the model the call failed
when it didn't. A model that has learned to retry refused calls repeats them,
and the refusal text competes with the real reason for any later refusal.

**Built-in.** `ClaudeAgentOptions.hooks`, with these events:

- **`PostToolUse`** returns `hookSpecificOutput.additionalContext`. The text
  reaches the model right after a call that succeeded, so the call isn't
  lost and nothing reads as a failure.
- **`PreToolUse`** (or `PostToolUse`) returns `continue_: False` with a
  `stopReason`. This ends the turn cleanly for a parked task, instead of a
  refusal followed by an interrupt.
- **`Stop`** fires when the agent ends its turn. A note that arrived at the
  last moment can be delivered there (`decision: "block"` with the note as the
  `reason` keeps the session going), replacing the "take notes after the
  ResultMessage, then query again" branch in `_converse`.

```python
from claude_agent_sdk import HookMatcher

async def deliver_notes(hook_input, tool_use_id, context):
    if held := await self.take_notes():
        return {"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": note_between_steps(held, call=False),
        }}
    return {}

async def end_parked_turn(hook_input, tool_use_id, context):
    if self._park_on:
        self._park_cut = True
        return {"continue_": False,
                "stopReason": "Parked: waiting on other tasks; dex resumes this session."}
    return {}

options = ClaudeAgentOptions(
    hooks={
        "PreToolUse":  [HookMatcher(hooks=[end_parked_turn])],
        "PostToolUse": [HookMatcher(hooks=[deliver_notes])],
    },
    can_use_tool=decide,   # the policy and the diffs stay here (see below)
    ...
)
```

**Keep in `can_use_tool`:**

- **The permission policy.** An escalation parks for as long as the operator
  takes to answer, and hook callbacks time out after 60 seconds by default
  (`HookMatcher.timeout`).
- **The diff preview.** It needs to run before the write, which
  `can_use_tool` already does.

**Files**
- `src/dex/runner.py`:
  - Add `hooks=` to the options built in `run`.
  - Remove the parked branch and the notes branch from `_with_diffs`.
  - In `_converse`, simplify the "parked but kept working" interrupt and the
    after-the-result note delivery. With a `Stop` hook, both go.
  - Change `note_between_steps`'s wording for `call=True`: it no longer
    replaces a call.
- `src/dex/codex.py`, `src/dex/tools/codex_hook.py`, `src/dex/antigravity.py`,
  `src/dex/tools/agy_hook.py`: these already send every call through dex's
  PreToolUse gate, which goes through the same policy. Check that each gate can
  also return "stop the turn" for a parked task and "add context" for a note.
  I haven't checked whether Codex's or `agy`'s hook protocol has a field for
  adding context to a call that succeeded. If one doesn't, keep the refusal
  path for that harness only.
- `tests/test_task_messages.py`: notes arrive as added context after a call
  that succeeded, not as a refused call.
- Add a parking test: a call after `wait_for_tasks` ends the turn with no
  interrupt.

### 4. Smaller Claude items, optional

- **`max_budget_usd` / `task_budget`.** `max_budget_usd` makes the CLI stop a
  run at a dollar cap. `task_budget` (`{"total": tokens}`) tells the model how
  much budget it has left, so it can wrap up rather than being cut off. Either
  would back a per-task budget setting if one is wanted. Files:
  `src/dex/runner.py`, `src/dex/config.py`.
- **`enable_file_checkpointing`.** The CLI records each file edit and can
  rewind a session to a checkpoint. That could become an "undo this attempt"
  for edits made through Write and Edit. Scripts that write files aren't
  covered, so it doesn't replace the end-of-run count in `src/dex/changes.py`.
- **Connection retries.** `_converse` retries a turn when the result looks like
  a connection error. The CLI already retries API errors internally. Before
  removing dex's retry, check in the stored events which errors it actually
  catches.

---

## OpenCode: move from `opencode run` to a long-lived protocol

**Now** (`src/dex/opencode.py`, `src/dex/tools/opencode_gate.js`,
`design/28_opencode.md`). Each turn runs `opencode run --standalone --format
json --session …` as a new process, with the brief sent on stdin.
`OpencodeClient` turns the JSON event lines into Claude SDK messages. Several
workarounds come from the one-process-per-turn model:

- **MCP tools missing at the start of a run.** dex's MCP server is named in
  the inline config and connects a moment after the run starts, so the first
  step often lists none of dex's tools. `TOOLS_NOTE` tells the model to ignore
  that in the system prompt.
- **The last call's usage is missing.** `opencode run` exits before printing
  the final call's tokens, so `_count_the_rest` reads them from a session
  export afterwards.
- **An interrupt ends the process** (`_end_process`, SIGINT then SIGKILL on
  the process group), and the next turn starts a cold process.
- **Cold starts.** `_warm` loads the config once after the plugin changes,
  because a first start can hang. A cold local model needs
  `LOCAL_STARTUP_TIMEOUT_S`.
- **dex's instructions are prepended** to the first message
  (`<dex-instructions>`) rather than given as a system prompt.

**Built-in.** OpenCode 2.4.5 ships two long-lived interfaces:

- **`opencode acp`.** This is the Agent Client Protocol: JSON-RPC over stdio,
  the same kind of protocol as the `codex app-server` that `src/dex/codex.py`
  already uses. The flow:
  - `initialize`, then `session/new` with `{cwd, mcpServers}`, or
    `session/load` to resume.
  - `session/prompt` runs one turn and returns a `stopReason`. While the turn
    runs, the agent streams `session/update` notifications: message and
    thought chunks, tool calls and tool-call updates, and plans.
  - `session/cancel` interrupts the turn and keeps the process.
  - The agent calls back with `session/request_permission` before a call it
    has been told to ask about, and dex replies with an allow or reject
    option.
- **`opencode serve --stdio`** (or `serve --port`). This is OpenCode's own v2
  API: sessions, messages, abort and an event stream.

`acp` is the better fit. dex already writes a client of this shape for Codex,
and ACP is a published protocol, so it changes less between OpenCode releases
than the plugin hook API (`api.tool.hook("execute.before")`), which has already
changed once.

**What this fixes**
- **Missing tools.** MCP servers named in `session/new` are connected before
  the first prompt. Delete `TOOLS_NOTE` and its paragraph in the brief.
- **Missing usage.** It arrives on the stream for every call. Check whether
  OpenCode's ACP sends it as a usage update, or only in the `session/prompt`
  result. Either way, delete `_count_the_rest`.
- **Interrupts and cold starts.** `session/cancel` interrupts without a
  restart, and one process per task (or one shared by all tasks) removes the
  cold start and `_warm`.
- **Resumes.** `session/load` replaces the `--session` flag and the
  `ses_…`-prefix check in `_resumable` (`src/dex/runner.py`).

**What stays**
- **The gate plugin, for now.** An ACP permission reply can only allow or
  reject a call. It can't rewrite the call, and ideation's confined shell
  commands (`PermissionPolicy._confined`, `sandbox.confine`) need the command
  rewritten. Either keep `opencode_gate.js` for rewriting and let ACP carry the
  rest, or give OpenCode's shell tool a wrapper that confines every command
  itself, and drop the plugin.
- **The `dex-task` agent's permissions** (written by `install`). They change
  from `"*": allow` to `"*": ask`, so that every call reaches dex through
  `session/request_permission`. Keep `question`, `subagent`, `skill` and
  `browser` denied.
- **The rest.** `Bridge` (dex's in-process MCP servers over loopback HTTP),
  the Go-plan and local-model provider config, the API-key stripping and Go
  pricing (`rates`) all carry over.

**Files**
- `src/dex/opencode.py`: replace `OpencodeClient`'s process-per-turn core
  (`query`, `_start`, `_run`, `_handle`, `_end_process`, `interrupt`,
  `_count_the_rest`) with an ACP client. Model it on `CodexClient` in
  `src/dex/codex.py`: one process, JSON-RPC requests with ids, notifications
  turned into SDK messages, and `cancel` for interrupts. Keep `claude_shape`
  for mapping a tool call to the Claude tool it amounts to. In `install`,
  change the agent's permissions. Remove `TOOLS_NOTE` and `_warm`.
- `src/dex/tools/opencode_gate.js`: keep it, reduced to rewriting inputs, or
  delete it (see "What stays").
- `src/dex/runner.py`: in `_resumable`, resume by `session/load`. In `_client`,
  stop adding `TOOLS_NOTE`.
- `src/dex/prompts.py`: drop any OpenCode-only paragraph about tools that are
  missing on the first step.
- `design/28_opencode.md`: rewrite the protocol, permission and usage sections.
- `tests/test_opencode.py`: replace the JSON-line fixtures with a fake ACP
  agent (a small stdio script that replies to `initialize`, `session/new`
  and `session/prompt`, and calls `session/request_permission`). The
  `DEX_FAKE_AGENT` path must still never start OpenCode.

**Check first.** OpenCode's ACP is newer than its `run` command. Before porting,
run a short spike on a test port with a Go model to confirm four things:

1. HTTP MCP servers in `session/new` are honoured.
2. Thinking chunks are streamed.
3. Per-call token usage is reported.
4. `session/request_permission` fires for every call under `"*": ask`.

If one of them is missing, `serve --stdio` (the v2 API) is the fallback with
the same benefits.

---

## Waiting for work and polling it

Both harnesses can start work, keep it running after the turn ends, and wake
the session when it finishes. All of what follows was checked live on
2026-12-08 against the bundled Claude CLI 2.1.286 and OpenCode 2.4.5.

### What the harnesses provide

**Claude Code (and so the Agent SDK)**

- **Background shell commands.**
  - `Bash` with `run_in_background: true` returns at once with a task id; the
    output goes to a file.
  - `TaskOutput` reads that output, `TaskStop` ends the job, and `Monitor`
    waits on a condition with an until-loop. Foreground `sleep` is blocked.
- **Background subagents.**
  - The `Agent` tool runs in the background by default.
  - Its result comes back as a `<task-notification>`; the model is told not to
    poll for it.
- **The wake-up.** When background work finishes, the CLI starts a new turn by
  itself, with the notification as its input, and that turn ends in a second
  `ResultMessage`. In the live check, `sleep 8` was backgrounded, the turn
  ended ("Started."), and 8 seconds later a second turn reported the output.
- **What the SDK streams about it.** `SystemMessage` subclasses, all in
  `claude_agent_sdk.types`:
  - `background_tasks_changed`: the live list of background jobs.
  - `TaskStartedMessage`, `TaskProgressMessage` (tokens, tool uses, time so
    far), `TaskUpdatedMessage` (`patch.status`) and `TaskNotificationMessage`
    (`status`, `output_file`, `summary`).
  - A job is finished when either of the last two reports a status in
    `TERMINAL_TASK_STATUSES`. A job stopped with `TaskStop` may only send
    `task_updated`.
- **MCP tasks** (MCP spec 2025-11-25, `tasks/get`, `tasks/result`).
  - An MCP tool can answer with a task instead of a result. The CLI then moves
    the call to the background, polls `tasks/get` itself, and delivers the
    result as a notification ("started server-side task … you'll receive a
    notification with the result when it completes").
  - The `mcp` package in `.venv` (2.1.1) has the server side (`CreateTaskResult`,
    `GetTaskRequest`, `TaskStatusNotification`).
  - **But** it sits behind a server-side rollout flag (`tengu_mcp_tasks`, off
    by default) and can be switched off with
    `CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND`. It can't be relied on yet.
- **Hooks.** `SubagentStart` and `SubagentStop` fire around subagents.

**OpenCode**

- **Background shell and code runs.**
  - A `shell` or `execute` call still running after its timeout (2 minutes by
    default) moves to the background and keeps running.
  - With `background: true` it starts there.
- **Background subagents.**
  - Subagents always run in the background: the call returns at once with a
    child session id.
  - The child's last reply comes back each time it goes idle, as
    `<background-result kind="subagent">`.
- **The wake-up.**
  - A finished job sends a `<background-result>` message that wakes the
    session, even after the turn ended.
  - Background work is cancelled by the id in its tag; a cancelled job sends
    no result.
  - The model is told not to poll, sleep, or run the work again.
- **What ACP shows.** The woken turn arrives as plain `session/update`s
  (thinking, text, tool calls) with **no `session/prompt` pending**, and no
  result marks its end; `usage_update` follows it. In the live check, a
  backgrounded `sleep 12` woke the session 12 seconds after the turn had ended
  ("started"), and the woken turn reported `BG-DONE`.

### The gap in dex today

`_converse` (`src/dex/runner.py`) ends the run at the first `ResultMessage`
once nothing is queued. The client is then closed, which kills the CLI or the
`opencode acp` process **and every background job in it**, and the wake-up
turn never happens.

- **Claude.** dex tasks do use this. The events table holds 34 `Monitor`, 32
  `TaskOutput`, 29 `TaskStop` and 30 `Agent` calls, across 56 tasks.
  A task that backgrounds a render and ends its turn to wait loses the render.
- **OpenCode.** A command that runs longer than 2 minutes (a render, a test
  suite) is moved to the background on its own, so the model may end its turn
  expecting a wake-up that dex cuts off. Under `opencode run` the process
  exited at the end of the turn, with the same loss.

### What to change

1. **Keep the run open while background work is pending.**
   - **Claude.** In `_converse`, track active background task ids:
     - add on `TaskStartedMessage` or `background_tasks_changed`;
     - remove on a terminal `TaskUpdatedMessage` or `TaskNotificationMessage`
       (`TERMINAL_TASK_STATUSES`).
     - At a `ResultMessage` with nothing queued, don't `break` while any are
       active: count one more turn due (`due += 1`) and keep reading, because
       the CLI's wake-up turn ends in its own `ResultMessage`.
   - **OpenCode.** In `OpencodeClient`:
     - track background jobs from tool results that say they moved to the
       background (and from subagent calls, which dex refuses today);
     - treat `session/update`s that arrive with no prompt pending as a woken
       turn: start a turn (`_in_turn`, a new `_turn_started`) on the first one
       and finish it with a `ResultMessage` after `usage_update`, or after a
       quiet period;
     - expose `pending_background()` so `_converse` asks the client rather
       than knowing each harness.
   - **Both.** Put a cap on the wait (a setting, e.g. 2 hours) after which
     dex ends the run as it does now. While it waits, the task keeps its slot
     and shows "waiting on background work" as its activity.
2. **Show it.** Map the SDK's task messages to the task's activity (task
   started, progress with tokens and tool uses, finished) in `_observe`, the
   same way the panel shows tool calls, and do the same for OpenCode's.
3. **dex's own waiting (`wait_for_tasks`) stays as it is.** It parks the run,
   which ends its process and frees its slot, and resumes the session when the
   tasks are done. That is the right shape for waiting on another dex task,
   which can take hours and must survive a restart. The harnesses' background
   jobs live inside one process and die with it, so they suit work measured in
   minutes: a render, a test run, a subagent.
4. **Later, when MCP tasks ship.**
   - `wait_for_tasks` (and `start_task`) could answer with an MCP task. Claude's
     CLI would then poll dex for the result and wake the session, with no
     prompt asking the model not to poll, and `task_status` polling would end.
   - That only fits short waits, because it keeps the process and the slot. So
     use it for a dependency that is already running and close to done, and
     keep parking for the rest.
   - Server side: `src/dex/runner.py` (`_task_tools`, which builds the dex MCP
     server). Gate it on the client advertising `tasks` in its MCP
     capabilities.
   - OpenCode has no MCP task support yet that I found. There, the same effect
     needs dex's tool to return at once and dex to send the result later, as a
     note delivered with `session/prompt`.

**Files:**
- `src/dex/runner.py` (`_converse`, `_observe`)
- `src/dex/opencode.py` (woken turns, `pending_background`)
- `src/dex/codex.py` and `src/dex/antigravity.py` (`pending_background()`
  returning nothing until they are checked)
- `tests/test_task_messages.py` (a run that stays open for a background job,
  and one that ends at the cap)
- `tests/test_opencode.py` (a woken turn after `session/prompt` returned)

**As built (2026-12-08).**
- **Claude.** `_converse` keeps `_background` from `TaskStartedMessage`
  (add), a terminal `TaskNotificationMessage` or `TaskUpdatedMessage`
  (remove), and `background_tasks_changed` (replace).
  - At the last `ResultMessage`, if anything is left, the run goes idle
    instead of ending. Its activity reads "waiting on background work: …".
  - The first non-system message after that is the harness's own turn
    (`due += 1`), and the run ends at its result once nothing is left.
  - A message typed while idle is sent as the next turn, with no interrupt.
  - A job's end is a line in the task's activity ("Job completed: …"). Progress
    messages are not shown yet.
  - The SDK keeps stdin open only for agent tasks, because a background shell
    (a dev server, `tail -f`) may never end. So the cap is
    `DEX_BACKGROUND_WAIT_S` (2 h) while an agent task is among the jobs, and
    `DEX_BACKGROUND_SHELL_WAIT_S` (30 min) when only commands are left.
- **OpenCode.** A finished tool call whose `rawOutput.metadata.status` is
  `"running"` (OpenCode's "Command moved to the background", with `shellID`
  and `pid`) is a job; `pending_background()` drops jobs whose process is gone.
  - An update with no turn under way starts a woken turn.
  - It ends with a `ResultMessage` once nothing has come for `WOKEN_QUIET_S`
    (30 s; 180 s for a local model) and no call is under way.
  - Subagents are refused at dex's gate, so only commands reach this today.
- Codex and Antigravity send no task messages, so they wait on nothing (no
  change was needed there).
- `GENERATION_SYSTEM` now tells the agent that background work holds the task
  open, to end its turn rather than poll, and to stop a dev server it no longer
  needs. The ideation brief's dev-server line says the same.
- Also fixed on the way: a park wrote `blocked` while an earlier `running`
  write could still land after it; the runner now waits for its pending state
  writes first.

---

## Keep: custom on purpose

These look like rebuilt features but go beyond what any one harness offers:

- **Skills** (`src/dex/skills.py`, `skills_listing` in `src/dex/prompts.py`).
  dex builds Claude Code's skill pattern itself, one line per skill and then
  "read `SKILL.md`", with `setting_sources=[]` turning the native skills off.
  On top of that it adds content-hash versions, enablement per project, a work
  copy per task, promotion of helpers, and the same skills on every harness.
  The SDK's `skills=` / `plugins=` options would only cover Claude.
  - **Separate fix.** `skills/game-story/<ver>/SKILL.md` is 74 KB and gets
    read whole. Split it into a short `SKILL.md` plus reference files the
    agent opens when it needs them. That helps every harness.
- **`ask_user`** (`_ask_user_server` in `src/dex/runner.py`) instead of
  `AskUserQuestion`. It reuses answers within a project, answers utility
  questions itself, keeps a question open across a restart, and serves every
  harness over `Bridge`.
- **The task graph** (`start_task`, `wait_for_tasks`, `src/dex/deps.py`)
  instead of SDK subagents. Its tasks persist in Postgres, survive restarts,
  own packages and run on any harness. SDK subagents live inside one session.
- **The permission policy** (`src/dex/permissions.py`) and **the ideation
  sandbox** (`src/dex/sandbox.py`). Claude Code has permission rules and a
  seatbelt sandbox (`ClaudeAgentOptions.sandbox`), but only for Claude, and
  dex's rules (other tasks' packages, no content from power tasks, linked
  sources read-only) can't be written as Claude Code's rules.
- **The running cost estimate** (`src/dex/pricing.py`). The SDK reports
  `total_cost_usd` only when a run ends, and the panel shows spend while it
  runs. Subscription harnesses report no dollars at all.
- **Resume and compaction.** These already use the SDK (`resume=`, `/compact`
  and the `compact_boundary` message).
