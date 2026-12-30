# 09 · Costs, tokens and usage limits

## Summary

Agent work spends money, and on a Claude subscription it also spends **limit
windows** that, once exhausted, fail every task in flight. dex tracks both:

- **Cost** — a running estimate while a task works, replaced by the agent's own
  authoritative total when it finishes.
- **Tokens** — input, cache reads and writes, output, and **thinking split out of
  output**, so "what did the thinking cost" is answerable.
- **Throughput** — input and output tokens per second, for every agent kind,
  live in the task panel (the last minute) and per bucket on the dashboard.
- **Usage limits** — dex reads how much of each window is gone and **holds new
  work just short of the edge**, releasing it by itself when the window rolls
  over.

| Module | Responsibility |
|---|---|
| `src/dex/pricing.py` | List prices, `estimate()`, `tokens()` |
| `src/dex/runner.py` | `_accrue`, result handling, rate-limit readings |
| `src/dex/store.py` | `CostStore`, `SettingsStore.record_limit`, `work_held` |
| `src/dex/usage.py` | `UsageWatcher` — hold, release, probe |
| `src/dex/throughput.py` | `Meter` — times model calls for tokens per second |
| `scripts/backfill_throughput.py` | Times past tasks' calls from their stored events |
| `web/src/components/CostDashboard.tsx` | Spend over time, by model or project |

---

## Cost over a task's life

```mermaid
sequenceDiagram
    autonumber
    participant CLI as Agent CLI
    participant R as TaskRunner
    participant P as pricing
    participant DB as tasks row
    participant B as EventBus

    loop each AssistantMessage
        CLI-->>R: usage for this message
        R->>P: estimate(model, usage)
        P-->>R: dollars at list price
        R->>R: running total += dollars
        R->>DB: cost_usd = total · cost_is_estimate = true
        R->>B: cost {estimate: true}
    end
    CLI-->>R: ResultMessage
    R->>DB: cost_usd = total_cost_usd · cost_is_estimate = false
    R->>B: cost {estimate: false}
    R->>P: tokens(result.usage)
    R->>DB: input · cache_read · cache_write · output · thinking
```

The estimate exists only so a task shows a plausible number while it works
rather than nothing for minutes. Anything derived from it is labelled an
estimate, and the result's figure supersedes it.

### The estimate

```mermaid
flowchart LR
    U["usage"] --> I["input × in-price"]
    U --> CR["cache_read × in-price × 0.1"]
    U --> CW["cache_write × in-price × 1.25"]
    U --> O["output × out-price"]
    I & CR & CW & O --> SUM["÷ 1,000,000"]
```

`price_for(model)` matches exactly first, then the **longest known key contained
in the id**, so dated snapshots and provider prefixes still price correctly;
unknown models fall back to a default.

A pricing failure costs only the estimate — `_accrue` is guarded separately so
it never takes down the tool and text events in the same message.

---

## Thinking tokens

```mermaid
flowchart TB
    OUT["output_tokens<br/>(what is billed as output)"]
    OUT --> TH["thinking_tokens<br/>from output_tokens_details"]
    OUT --> VIS["visible = output − thinking"]
```

**Thinking is a subset of output, never an addition to it.** The API bills
thinking as output, so nothing was ever missing from the dollar total; it simply
could not be split out. Summing `output_tokens + thinking_tokens` double-counts
every thought.

| Rule | Where |
|---|---|
| Read tokens from the **result**, not streamed messages | Only the result carries `output_tokens_details` |
| Clamp thinking to output | A subset exceeding its whole is a report dex does not understand |
| Missing counts read as 0 | Per-message usage generally lacks the detail |
| Aggregates report `visible = output − thinking` | So the three always reconcile |

Aggregates report the same windows as cost — day, week, 30 days, all time.

---

## Where spend shows up

```mermaid
flowchart TD
    T[("tasks<br/>cost_usd · model · project ·<br/>thread_id · token columns")]
    T --> TOT["totals()<br/>day · week · month · all"]
    T --> TOK["token_totals()<br/>with thinking and visible"]
    T --> THR["by_thread()<br/>a thread costs what it started"]
    T --> SER["series(since, bucket, group_by)<br/>model or project"]
    TOT --> MENU["Settings menu"]
    TOK --> MENU
    THR --> SIDEBAR["Thread list"]
    SER --> DASH["Cost dashboard"]
```

`model` is **resolved at submit time** and stored on the row, so the breakdown
stays correct after the global or per-project default changes. `group_by` is
validated against a fixed set rather than interpolated into SQL.

Cost figures are admin-only: a non-admin reading settings gets them omitted, and
`/api/costs` needs `manage_users`.

### Drilling down to tasks

Clicking a bar of the dashboard's chart, or one segment of it, lists the tasks
behind that slice right under the chart, ten to a page, largest cost first
(tokens or date on request); a task opens its own view (activity and files),
and back returns to the dashboard, slice and page included. **Whole bar**
widens a segment to its bar, clicking the same again or ✕ clears it.

`GET /api/costs/tasks` takes the chart's own `period`, `granularity`, `group`,
`projects` and `offset`, plus `bucket` (a bucket's start exactly as
`/api/costs` sent it), `series` (repeated: the group's names, several for
Other), `source` (`usage` for cost and tokens, `lines` for code and asset
lines), `sort`, `page` and `limit`. It answers
`{tasks, total, cost, tokens | code, assets, page, limit, sort, source}`.
`CostStore.slice_tasks` reads through the same FROM/WHERE as `series` and
`line_series` (`_usage_scope`, `_lines_scope`, `_GROUPS`), so a slice's tasks
are exactly the rows its bar sums and their total is the bar's.

---

## Usage limits

### Where readings come from

There is **no endpoint to query usage**. The CLI attaches a rate-limit reading to
ordinary calls, so dex learns where the limits stand only as a side effect of
work.

```mermaid
flowchart LR
    RUN["a running task"] -->|RateLimitEvent| REC["record_limit()"]
    PROBE["a probe<br/>haiku · one word"] -->|RateLimitEvent| REC
    REC --> SNAP[("settings.limit_snapshot<br/>per window:<br/>utilization · status ·<br/>resetsAt · seenAt")]
```

A reading carries `unifiedWindows` — every window with its own figure — beside
the one it is nominally about. Folding in all of them is the difference between
knowing the five-hour window is nearly gone and knowing the seven-day one is
only half spent.

### Deciding to hold

```mermaid
flowchart TD
    C([check every 5 min<br/>and at startup]) --> PR{"_should_probe?"}
    PR -- yes --> PB["probe()"]
    PR -- no --> CL
    PB --> CL["closest_limit(snapshot)"]
    CL --> EACH["for each window"]
    EACH --> RS{"resetsAt passed?"}
    RS -- yes --> SKIP["ignore — says nothing<br/>about the new window"]
    RS -- no --> SP["spent = utilization,<br/>else from status"]
    SP --> WORST["keep the nearest to its limit"]
    WORST --> W{"used ≥ 0.95?"}
    W --> OV{"operator override<br/>still in its window?"}
    OV -- yes --> USEOV["wanted = override"]
    OV -- expired --> CLR["clear override"] --> USEW
    OV -- none --> USEW["wanted = used ≥ 0.95"]
    USEOV --> CH
    USEW --> CH{"changed?"}
    CH -- yes --> SET["limit_paused = wanted<br/>emit settings<br/>rebalance queue now"]
    CH -- no --> DONE([done])
```

**Why 0.95, not 1.0.** A run already in flight keeps spending, so the last few
percent are what it needs to finish rather than fail part-way.

**When utilization is absent** — some plans report only a status — the status is
the fallback:

| Status | Treated as |
|---|---|
| `rejected` | 1.0 — spent |
| `allowed_warning` | 0.95 — the CLI saying "approaching", the same thing the threshold catches |
| `allowed` | 0.0 |

### Holding work

```mermaid
flowchart LR
    OP["operator Pause<br/>settings.paused"] --> WH{"work_held()<br/>paused OR limit_paused"}
    LIM["limit watcher<br/>settings.limit_paused"] --> WH
    WH -- true --> CAP0["task_capacity = 0<br/>chat_capacity = 0"]
    CAP0 --> RB["rebalance: park running runs"]
    WH -- false --> NORM["normal capacity"]
```

Holding is a reason for capacity to be zero, handled by the same machinery as
the operator's Pause ([02](02_task_lifecycle.md#how-many-run-at-once)). Every
caller asks `work_held()` rather than either flag, so a new reason to hold work
is one change in one place. It holds both pools: a design turn and a survey spend
tokens like anything else. The **inline planner calls** are what it does not hold
— they go through `chat_limiter`, which never consults the flag, so a held fleet
still answers in the chat.

### Probing, sparingly

```mermaid
flowchart TD
    Q([should probe?]) --> RUN{"any task running?"}
    RUN -- yes --> NO1(["no — readings arrive free"])
    RUN -- no --> WAIT{"any task waiting?"}
    WAIT -- no --> NO2(["no — the answer changes nothing"])
    WAIT -- yes --> AGE{"newest reading<br/>older than 4 min?"}
    AGE -- no --> NO3(["no — still fresh"])
    AGE -- yes --> YES(["yes — work is waiting<br/>on a stale answer"])
```

A probe is a real call — the cheapest model, one word — costing about three
cents. It is paid for only in the narrow case where the answer could change what
happens next: work is waiting, nothing is running to report on its own, and the
last reading may no longer be true. This is also what lets held work **release
itself** once a window rolls over with nothing running.

### The operator's override

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Auto
    Auto --> Overridden: operator toggles the limit hold
    Overridden --> Auto: window resetsAt passes
    note right of Overridden
        Stored as paused and until.
        The watcher honours it
        instead of its own reading.
    end note
```

Setting the hold by hand is stored as an **override**, not just a value, or the
watcher would undo it on its next pass. It expires with the window it was made
in, so one click cannot disable the guard permanently.

---

## Model and effort

| Setting | Scope | Read |
|---|---|---|
| `model` | Global default | At submit; stored on the task |
| `model:<project>` | Per-project override | At submit |
| Planner model | Global, or per project | Per planning call |
| `effort` | Global (`low` … `max`), or deployment default | At task start |

A task records the model it ran on, and effort is fixed at start, so changing
either affects new work while runs in flight keep what they were planned with.
Higher effort buys better work on hard problems and costs wall-clock and tokens
on easy ones — one high-effort run put 122 seconds of thinking before its first
token.

---

## Improvement opportunities

- **Cost is attributed to a task, and a skill has none.** A helper used by
  three projects shows its cost wherever it happened to be written, so the
  expensive capability and the expensive project are indistinguishable.
- **A survey spends before the plan card exists.** The operator sees a task
  chip and then a plan; the money spent deciding *how to split the work* is not
  separated from the money spent doing it.
- **Limit windows are read, not predicted.** dex holds work just short of the
  edge but cannot tell a task that will take ten minutes from one that will
  take an hour, so a long task started just inside the window still fails.

---

## Throughput: tokens per second

Every agent dex runs hands the runner the same three things, whatever its
transport: a **boundary** (the turn's prompt, a tool's result: new input), a
**token** (a block starting, a delta, a block ending, a tool call) and a
**usage** (a model call's tokens). `throughput.Meter` turns them into calls:

| | Measured over | Tokens |
|---|---|---|
| **in t/s** | boundary → first token (prefill) | input + cache write (cache reads are not read again) |
| **out t/s** | first token → last token (decode) | output, thinking included |

- A turn's first call also waits for the agent's process to start, so it has no
  prefill ("cold").
- A transport that hands over whole parts (OpenCode on a Go model, Antigravity
  when it does not stream) has no token where decoding began: such a call has
  no in t/s, and its out t/s runs from boundary to last token.
- Claude reports a message's usage per block and its final output count only in
  `message_delta`, which the runner now reads; OpenCode reports a step's usage
  after its tools have run, so a usage that names no call claims the oldest
  closed one. A usage-only message (OpenCode, Codex, Antigravity) or a
  `message_delta` ends its call.

`task_throughput` keeps, per task, hour and skill, the timed tokens and their
seconds; a bucket's rate is always its tokens over its seconds, never an
average of rates. Each `cost` event carries the change as `throughput`
(`in`, `inS`, `out`, `outS`), which the task panel sums over the last minute.
`scripts/backfill_throughput.py` times older tasks from their stored events
(the same meter), shares each hour's `task_usage` tokens over its calls, and
marks the rows `inferred`.

Before this, `task_usage.output_tokens` for Claude held each message's output
as its first block began (a few percent of the real count); the backfill scales
a Claude task's output up to its result's total where that total is its own.


### The machine behind a local model

A local model (`oc:local/…`) runs behind `scripts/local_model_proxy.py`, which
reads the Mac and its model server every few seconds: power from the adapter
and the battery's flow, DRAM bandwidth and the GPU's busy share and clock
(`scripts/mac_metrics.py`, IOReport, no root), the server's tokens per second
and the FP16 work they take. Every chat completion it forwards carries the
latest reading as an extra `dex_machine` field (on a stream's first chunk, any
chunk once a newer reading exists, and its closing chunk), which
OpenAI-compatible clients ignore. The run's bridge reads it
(`antigravity._read_sse`), OpenCode's client hands it to the runner as a
`machine` system message, and the runner records a `machine` event at most
every 5 s (`MACHINE_EVERY_S`).

The task panel's first header item opens them, one figure a line
(`web/src/machine.ts`): a local model's popup always has every line, a dash
where a value is missing; a cloud model's only the lines it has (its tokens
per second), and no button with nothing to show.

### A local model's token stats come from the router

The agent's own reports of a local model's tokens add up wrong: OpenCode's
per-step usage for one ran to a 4-billion-token context and rates of hundreds
of thousands of tokens a second, figures no Mac produces. The model router
(`scripts/model_router.py`), which every local request goes through, counts
them itself: it asks each server for the reply's own `usage` chunk
(`stream_options.include_usage`), and every request carries the task's id
(`X-Task-Id`), so `/api/tasks?ids=…` sums what a task's requests read, wrote,
cached, and how long the server spent reading prompts and generating -- and,
since DEX-485, the latest request's prompt size, the context window's size
now.

While a local task runs, the runner reads that endpoint every
`PROXY_STATS_EVERY_S` and records it as a `proxy_stats` event when it has
moved (`runner._proxy_stats_loop`; a router without the endpoint ends the
poll, and a cloud model's stats stay the agent's). The task panel reads a
local model's tokens per second and context size from those counts -- input
over the seconds spent reading prompts, output over the seconds spent
generating, the latest prompt as the context -- and shows a dash where the
router has counted nothing, rather than the agent's figures
(`web/src/throughput.ts` `proxyRates`, `components/TaskPanel.tsx`). The
popup's "this task" lines are the same counts; the server's own rates stay
the machine reading's.

The readings are also what the dashboard reads: the runner files the
difference of each moved reading into `task_usage` — cost and tokens, by
hour and skill, input minus cached as the boxes count it — so a local model's
spend shows in the cost dashboard and in its mirror on dex-remote like any
other's. The baseline is what the task's rows already hold, so a resumed
task's earlier spend is not counted twice, and a router that forgot (its own
restart) files nothing until it counts past the baseline. What ran before the
filing existed is filed by `scripts/backfill_local_usage.py`, from the task
row's own cost and tokens, marked `inferred`.
