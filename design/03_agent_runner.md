# 03 · Agent runner

## Summary

The runner takes one claimed task and drives it through a **Claude Agent SDK
session** to completion. It owns three jobs:

1. **Build the session** — model, effort, working directory, system prompt, the
   brief, and a resume handle when there is one.
2. **Police it** — every tool call passes through a permission policy that
   auto-approves the work a task legitimately needs and escalates the rest.
3. **Translate it** — every message the SDK yields becomes a bus event, so the
   UI can render streamed text, collapsed thinking, tool calls, diffs,
   questions and cost as they happen.

Only inference leaves the machine. The agent loop, every tool call, test runs
and renders all execute locally inside the task's directory.

| Module | Responsibility |
|---|---|
| `src/dex/runner.py` | `TaskRunner` — session, events, operator prompts, outcome |
| `src/dex/permissions.py` | `PermissionPolicy` — the `can_use_tool` callback |
| `src/dex/prompts.py` | System prompts and briefs for generation and design turns |
| `src/dex/diffs.py` | A before/after preview of a file edit |
| `src/dex/pricing.py` | List-price estimate and token accounting |
| `src/dex/fake_agent.py` | Scripted runner for offline UI work (`DEX_FAKE_AGENT=1`) |

---

## Anatomy of a run

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant R as TaskRunner
    participant P as PermissionPolicy
    participant SDK as ClaudeSDKClient
    participant CLI as Claude Code CLI
    participant B as EventBus

    W->>R: run()
    R->>R: mkdir task_dir · state running
    R->>R: refresh utils/API.md
    R->>R: build brief (generation or design)
    R->>SDK: open(options)
    SDK->>CLI: spawn subprocess (stdio)
    R->>SDK: query(brief)
    loop receive_response()
        CLI-->>SDK: message
        SDK-->>R: StreamEvent / Assistant / User / Result …
        R->>B: translated events
        opt tool call
            CLI->>P: can_use_tool(name, input)
            P-->>CLI: allow / deny (may escalate)
        end
    end
    R->>R: succeeded, failed, paused, cancelled or archived
    SDK->>CLI: close
```

### Session options

| Option | Value | Why |
|---|---|---|
| `cwd` | the task's directory | A relative path lands in the package. Starting at the repo root once left a 15 MB `media/` beside dex's own source. |
| `system_prompt` | `claude_code` preset + `GENERATION_SYSTEM` or `DESIGN_SYSTEM` | Keep Claude Code's tool competence; add dex's rules |
| `include_partial_messages` | `true` | Token deltas, so text streams instead of arriving a block at a time |
| `thinking` | `adaptive`, `display: summarized` | Without a display the CLI omits thinking from the stream entirely — one run spent 122s thinking with the panel showing nothing |
| `effort` | settings, else config | Read at task start, so a run keeps the effort it was planned with |
| `resume` | `resumed_from` | Continue the earlier conversation instead of starting over |
| `setting_sources` | `[]` | Ignore any local `.claude` config; the brief is the spec |
| `mcp_servers` | `dex` → `ask_user`, `utility_proposals_enabled` | The only way the agent reaches the operator |
| `can_use_tool` | policy, wrapped to emit diffs | See below |
| `env` | `DEX_CREATED_BY` = `task.attribution`, plus `DEX_SKIP_E2E` when the chat turned e2e off | What the run's writes are signed with: `dex` for the runs dex's own machinery set in motion (the ideation cycle, a todo, and everything they start), the maker's username or email otherwise. The skills' utilities read it — the ontology skill's `kg.py` records `created_by` on every graph row |

The whole run is bounded by `task_timeout_s`.

---

## What a task may do on its own

```mermaid
flowchart TD
    T([Tool call]) --> RO{"Read-only?<br/>Read · Glob · Grep ·<br/>TodoWrite · WebSearch · WebFetch"}
    RO -- yes --> ALLOW([auto-allow])
    RO -- no --> MCP{"mcp__dex__*?"}
    MCP -- yes --> ALLOW
    MCP -- no --> WR{"Write · Edit ·<br/>MultiEdit · NotebookEdit?"}
    WR -- yes --> IN{"Path inside task_dir<br/>or an extra writable root?"}
    IN -- yes --> ALLOW
    IN -- no --> SIB{"Another task's package<br/>in the same project?"}
    SIB -- yes --> REF([refuse — never escalated])
    SIB -- no --> ESC([escalate])
    WR -- no --> BASH{"Bash?"}
    BASH -- no --> ESC
    BASH -- yes --> CH{"Contains ; && || | ` $( >( ?"}
    CH -- yes --> ESC
    CH -- no --> DG{"Program in DANGEROUS?<br/>rm sudo git npm pip curl …"}
    DG -- yes --> ESC
    DG -- no --> AL{"Program in ALLOWED_COMMANDS?<br/>python pytest manim node playwright ffmpeg …"}
    AL -- yes --> ALLOW
    AL -- no --> ESC
```

- **Reads are free anywhere in the workspace**; **writes are confined** to the
  task's own directory. A project-wide task's directory is the whole project.
- **Another task's package is read-only, and that one is a refusal.** See
  [Reading the neighbours](#reading-the-neighbours).
- A design turn adds `widgets/` as an **extra writable root**, because widget
  code is shared across projects and cannot live inside any one of them.
- **Every** task adds `datasets/<project>/` as an extra writable root — not
  only tasks that were given an upload. A task that downloads a source, or
  builds an index beside one, is doing the work it was asked to do; one that
  had to ask before touching it would stop on its first real step. See
  [13](13_source_material.md).
- The Bash check is on the **first word**, so any chaining or substitution
  character escalates — it could smuggle a second command past the check.
- The program is matched by **basename**, so the guides name
  `{workspace}/node_modules/.bin/playwright` directly. `npx` stays off the list
  because it downloads a missing package.
- Paths are resolved before comparison, so `../` cannot walk out of the
  directory.

### Reading the neighbours

A task may **read** the other packages in its project, and may not **write** to
them.

Reading them was forbidden by the brief until it was not: *"Do not read, write,
or reason about other packages."* That left the project guide as the only
source of a convention the guide does not always spell out — how this project
names things, how a similar deliverable was laid out, which helper a neighbour
reached for. Looking is the cheapest way to answer those, and the packages are
right there.

The policy never blocked it. Reads have always been auto-approved with no path
check at all, so the rule lived entirely in the brief and held only as long as
the agent obeyed it.

**The write half does not work that way.** `auto_approve` turns every
escalation into an allow, so a rule expressed as a question stops being a rule
the moment that toggle is on — and inviting a task to look at its neighbours is
exactly when a stray `Write` becomes plausible. So this one is refused in
`_refuse_reason`, before escalation is considered, and the operator is never
asked.

| Path, from a package task | Write |
|---|---|
| its own directory | allowed |
| `datasets/`, an enabled skill's `utils/` | allowed — extra writable roots |
| a sibling package | **refused, not escalated** |
| the project's `utils/`, `AGENTS.md`, `widgets.json`, `skills.json` | escalates — project-level, not somebody else's work |
| another project, dex's source | escalates, as before |

A sibling is identified structurally: a path under the project directory whose
first component is neither this task's own directory nor one of the
project-level entries in `NOT_A_PACKAGE`. A **project-wide** task has the
project *as* its directory, so every package is inside `task_dir` and the rule
never fires.

Relative paths are resolved against the **task directory**, because that is the
agent's cwd. `_within` resolves against whichever root it is testing, which
would read `../three-sum/x.py` as a path under the project and miss it.

Two things the brief asks for that nothing enforces: that a neighbour is
treated as an example rather than a dependency — it may be mid-build, since
tasks queued together run at the same time — and that a convention is copied
rather than a file.

### Escalation

```mermaid
sequenceDiagram
    participant CLI
    participant P as Policy
    participant R as TaskRunner
    participant S as Settings
    participant B as EventBus
    actor O as Operator

    CLI->>P: can_use_tool(Write, /elsewhere)
    P->>R: escalate(id, tool, input, reason)
    R->>S: auto_approve?
    alt auto-approve on
        R->>B: approval {auto: true}
        R->>B: approval_resolved allow
        R-->>P: allow
    else off
        R->>B: approval
        R->>R: _park(id) → state awaiting_input
        O->>R: POST /tasks/{id}/approve allow|deny
        R->>B: approval_resolved
        R->>R: state running
        R-->>P: decision
    end
    P-->>CLI: Allow or Deny("The operator declined: …")
```

`auto_approve` is read **at the moment of escalation**, not at task start, so
turning it on releases runs already in flight. `set_auto_approve(True)` also
resolves every approval already parked. It never answers a *question* — that
still needs a person.

### Parking

Both questions and approvals use one primitive: `_park(key)` creates a future,
records it in `task.pending`, moves the task to `awaiting_input`, and awaits it.
The HTTP route resolves the future through `TaskManager.answer()`. Futures exist
only in the process running the task, which is why `merge_live()` overlays them
onto rows read from the database.

---

## Asking the operator

The agent reaches a person only through the `dex` MCP server:

```mermaid
flowchart TD
    A(["mcp__dex__ask_user<br/>{question, options, kind}"]) --> E["emit question"]
    E --> K{"kind == 'utility'<br/>and options present?"}
    K -- no --> PARK["park → awaiting_input"]
    K -- yes --> S{"utility_proposals<br/>setting on?"}
    S -- no --> PARK
    S -- yes --> AUTO["answer = options[0]<br/>emit question_answered {auto}"]
    PARK --> ANS["operator answers<br/>emit question_answered"]
    AUTO --> RET([return answer to agent])
    ANS --> RET
```

The shared-utility question is still **asked** when dex answers it, so the
decision is recorded where the operator can see it — it simply does not park the
task on a doorbell nobody needs to hear. The guides fix the option order so the
first is the affirmative one. See [08](08_shared_utilities.md).

---

## Translating the stream

```mermaid
classDiagram
    direction TB
    class SDKMessage {
        <<interface>>
    }
    class StreamEvent {
        content_block_start
        content_block_delta
        content_block_stop
    }
    class SystemMessage {
        subtype init → session_id
    }
    class AssistantMessage {
        TextBlock
        ThinkingBlock
        ToolUseBlock
        usage
    }
    class UserMessage {
        ToolResultBlock
    }
    class RateLimitEvent {
        rate_limit_info
    }
    class ResultMessage {
        total_cost_usd
        usage
        num_turns
        result
        is_error
    }
    SDKMessage <|-- StreamEvent
    SDKMessage <|-- SystemMessage
    SDKMessage <|-- AssistantMessage
    SDKMessage <|-- UserMessage
    SDKMessage <|-- RateLimitEvent
    SDKMessage <|-- ResultMessage
```

| SDK message | Events emitted | Side effects |
|---|---|---|
| `StreamEvent` block start | — | Remember `index → uuid:index` |
| `StreamEvent` text delta | `text_delta` | — |
| `StreamEvent` thinking delta | `thinking_delta` | Sets `_thinking_streams` |
| `StreamEvent` block stop | `block_end` | — |
| `SystemMessage` init | — | Persist `session_id` at once |
| `AssistantMessage` | `cost` (estimate) · `tool` · `thinking` if not streamed | `activity` = tool title |
| `UserMessage` | `tool_result` | — |
| `RateLimitEvent` | — | Record into the limit snapshot |
| `ResultMessage` | `cost` (authoritative) · `result` | Store cost, tokens, turns; post the design reply |

### Avoiding duplicates

Text arrives twice — as deltas, then as a completed `TextBlock` — so completed
text blocks are **always skipped**.

Thinking is harder. It usually streams, but some transports deliver it only as a
finished `ThinkingBlock`. Matching the block's text against what had streamed
duplicated every block, because the SDK yields the `AssistantMessage` *before*
the block's trailing `content_block_stop`, so the comparison ran against text
not yet recorded. The fix is a single flag:

```mermaid
flowchart LR
    D["any thinking_delta<br/>seen this run?"] -- yes --> SKIP["skip completed<br/>ThinkingBlocks"]
    D -- no --> EMIT["emit completed block<br/>as one thinking event"]
```

One delta anywhere proves the deltas are coming.

### Persisting the session immediately

`session_id` is written to the row the moment `init` arrives. If the server dies
mid-run, that is the only handle on the work the agent has already done, and it
is what `resume` needs.

### Auto-compact for follow-ups

A follow-up attempt (a message to a finished task) resumes its parent's whole
session. With "Auto-compact follow-ups" on in Settings (`auto_compact`, off by
default), a follow-up to a task that **succeeded** sends `/compact` to the
resumed session before its brief, so it starts from the agent's own summary of
that work rather than all of it. Only then: a pause or a wake resuming its own
row, a chat, a parent that failed or was cancelled, or a session on
Antigravity or OpenCode resumes whole. The compaction's result is not a turn
of the task (it would count as one, and the empty-resume checks rely on the
count); a compaction that fails is said in the panel and the session goes on
whole.

### Reporting never kills the run

`_observe()` wraps translation: a malformed message, a pricing error, or a
formatting slip costs a log line and a non-fatal `error` event. Errors from
*receiving* messages still fail the run — those mean the agent itself stopped.
State changes are emitted synchronously and **persisted in the background**, so
a slow write never blocks the agent loop.

---

## The pre-finish check

A run does not close on its last turn alone. When the turn ends with nothing
holding it open — no note to take, no background work left, no park — the agent
is given one more turn, the **review** (`runner._finish_review`,
`prompts.finish_review_prompt`), once per run. It carries:

- the request (the brief, or a design turn's message) and the follow-ups the
  run took while it worked;
- the skills the project has on, each with the thread its work belongs in;
- the tasks this one started, continued or waits on, and where they stand.

The agent checks the request all the way through: every part of it done by this
task or carried by the task that owns it, and every step the loaded skills make
mandatory for the work done. What it catches is the step skipped at the end — a
skill's mandatory final step (a game's TestFlight deploy) undone, a piece of
the request with no task in the thread that owns it. What was missed is done
before the summary: by the task itself, or by starting or continuing the task
that owns it — a run that starts work ends blocked and is resumed to finish
(doc 18). Nothing missed: the run closes on the summary of the turn before, as
it always did.

The scopes that carry the task tools get one (package, project, chat, design, a
power todo); a survey, a split, an ideation run and a power task without a todo
start nothing, so there is nothing for them to have missed starting. A parked
or failed run gets none. The review's own turn emits no `result` of its own —
the run's result is the turn before it — and it is harness-level, a turn in
`_converse`, so it holds for every agent dex runs. The turn can also do no
harm: an error in the review's own call (a refusal, a limit) or the run's time
limit catching it does not fail the run — the check is inconclusive, said in
the activity, and the run closes on the outcome the work before it earned
(`run._verdict`).

## Outcomes

```mermaid
flowchart TD
    RUN(["async with ClaudeSDKClient"]) --> X{"exit"}
    X -- normal --> OK{"already failed?"}
    OK -- no --> SUC["succeeded"]
    OK -- yes --> KEEP["stays failed"]
    X -- CancelledError --> CF{"task flags"}
    CF -- archived --> AR["archived"]
    CF -- preempted --> PA["paused"]
    CF -- neither --> CA["cancelled"]
    X -- TimeoutError --> FAIL["_fail: timed out"]
    X -- Exception --> FAIL2["_fail: type and message"]
    FAIL --> FF{"flags"}
    FAIL2 --> FF
    FF -- archived --> AR
    FF -- preempted --> PA
    FF -- neither --> AUTH{"auth error?"}
    AUTH -- yes --> HINT["failed + AUTH_HINT"]
    AUTH -- no --> FAILED["failed"]
```

`_fail()` checks the flags because the SDK reports a subprocess that vanished
under a cancellation as an ordinary error. Missing credentials — the most common
first-run failure — get a hint naming the real fix, since the SDK's own wording
("Please run /login") points the wrong way for a server.

Whatever the outcome, `finally` cancels every pending future so nothing stays
parked on a run that has ended.

### When the database disagrees

`set_state` emits before it writes. If the write is refused — the task was
archived out from under the run — `_correct_state()` reads the row back and
re-emits the real state. Without it the screen showed *paused* while the row
said *archived*, which made archiving look like it did nothing.

---

## Generation brief vs design brief

```mermaid
flowchart LR
    T([Task]) --> S{scope}
    S -->|package / project| G["generation_prompt<br/>project AGENTS.md prepended ·<br/>existing files noted ·<br/>{python} {task_dir} {workspace} filled"]
    S -->|design| DP["design_prompt<br/>guide · history · message ·<br/>look before you write ·<br/>build and test widgets"]
    S -->|survey| SV["survey_prompt<br/>message · attachments · links · guide"]
    G --> SYS1["+ GENERATION_SYSTEM"]
    DP --> SYS2["+ DESIGN_SYSTEM"]
    SV --> SYS3["+ SURVEY_SYSTEM<br/>allowed_tools = the five survey tools"]
```

A **survey** is the one scope whose tools are named rather than judged.
`allowed_tools` is set to the five survey tool names alone — no Read, no Bash, no
Grep — so the permission callback above never has an opportunity to allow
anything else. That is what makes "a thousand-page document never enters the
context" a property of the run rather than a request in a prompt. It also caps
at 24 turns: a survey that has not converged by then is not going to.
See [14](14_survey_and_anchors.md).

The generation brief deliberately says nothing about *what* to build. That is
the project guide's job; a deliverable spec baked in at this level once applied
to every project, and a yoga pose was asked for as an algorithm study package.
When a project has no guide, the brief says so and tells the agent to ask rather
than invent a format.

---

## Improvement opportunities

- **Every task copies every enabled skill before it starts.** That is how a
  promotion can publish a new version without losing the old one, and at
  ~780 KB for yoga it is free. It is unmeasured for an install with twenty
  skills, and it happens whether or not the task will write to one.
- **`max_turns` is global except for surveys.** A sweep over a hundred packages
  and a single pose get the same ceiling, so one is generous and the other is a
  cliff.
- **The permission policy is a path check, and skills widened what it covers.**
  Each new writable root — datasets, then skill `utils/`, then the skills root
  for design turns — was added separately. There is no single place that says
  what a scope may write, which is where the next one will be forgotten.
- **Read-only holds for the write tools, not for Bash.** A neighbour's package
  is refused to `Write` and `Edit`, but `python -c` is auto-approved and can
  open any path for writing. Argument inspection cannot close that — the
  allowlist exists precisely to run code — so the guarantee is real for the
  tools an agent actually writes files with and a convention everywhere else.
- **A redirect is not treated as chaining.** `;`, `&&`, `|` and `$(` all
  escalate, but `>` and `>>` do not, so `echo … > ../elsewhere/x` passes a
  check aimed at the first word. Blocking them would also stop the ordinary
  `cmd > out.txt`, which is why it has not been done.
- **Reads are unbounded.** Auto-approved with no path check at all, so a task
  can read another project, dex's own source, or anything else the process can
  open. The brief is the only thing that says otherwise, and it is now the only
  thing distinguishing "your project" from "the machine".

