---
name: qa
description: dex's end-to-end QA suite — start throwaway dex servers (fake agent, own database and port), drive the core flows over the API and the web app in a browser, optionally check real models at minimal cost, replay any part by tag, id or past failures, and aggregate every result into one list with the pass rate and a comment per flow.
---

# dex QA: end-to-end tests dex runs on itself

`utils.qa` tests dex the way it is used: tasks planned from chat, running side by
side, asking questions, waiting for approvals, starting subtasks and waiting for
them, being stopped, resumed, re-run, paused with their family, surviving a server
restart. Each **group** of flows gets its own dex server and runs on its own:

| Group | What it covers | Time |
|---|---|---|
| `core` | health and settings, projects and threads, chat → plan → parallel tasks, questions, approvals, notes to a running task, Stop/Resume/Re-run, the event log, stored state vs. events | ~40 s |
| `graph` | subtasks that block and wake their parent, a failed subtask, pausing a family, Prioritize, the concurrency ceiling | ~30 s |
| `recovery` | a server restart mid-run, packages, the live event stream | ~10 s |
| `browser` | the web app in Chromium (four pages at once): chat → plan → chips, the task pane and a question, Stop's confirmation, a phone's back and forward | ~25 s |
| `models` | **real models** (opt-in, never in `all`): a tool write and a question through `ask_user`, per model, with the cost of each | ~15 s a model |

```bash
<python> -m utils.qa list [--tags ui]                   # every flow, by group, with its tags
<python> -m utils.qa run core --out <dir>/core.json     # one group
<python> -m utils.qa run all --out <dir>                # every fake-agent group, one after another
<python> -m utils.qa report <dir> --out <dir>           # results.md + results.json
```

### Replaying part of the suite

Every flow has **tags** naming the features it exercises, across groups:

| Tag | Flows |
|---|---|
| `settings`, `projects` | health_and_settings; projects_and_threads |
| `chat` | chat_plan_confirm, browser_chat_to_tasks |
| `parallel` | chat_plan_confirm, state_writes_in_order, concurrency_ceiling, browser_chat_to_tasks |
| `questions` | question_and_answer, state_writes_in_order, browser_task_panel, model_question |
| `approvals`, `notes` | approvals; note_to_running_task |
| `lifecycle` | cancel_resume_rerun, failed_subtask, subtree_pause_resume, restart_mid_run, browser_stop_confirm |
| `state`, `events` | state_writes_in_order, event_log; event_log, live_stream |
| `graph`, `queue` | subtasks_block_and_wake, failed_subtask, subtree_pause_resume; prioritize, concurrency_ceiling |
| `recovery`, `packages` | restart_mid_run; packages |
| `ui`, `phone` | the four browser flows; browser_phone_back |
| `models`, `tools` | model_tool_write, model_question; both, as they use tools |

With no group named, `run` starts only the servers the chosen flows need:

```bash
<python> -m utils.qa run --tags questions lifecycle          # by feature
<python> -m utils.qa run --only approvals browser_phone_back  # by flow id
<python> -m utils.qa run --failed ~/.dex/qa/<stamp>/          # what failed in an earlier run
```

`--failed` takes group files, a run directory or a `results.json`. A failed
`<group>_server` result replays the whole group, and a failed model flow
(`model_question[<model>]`) replays on that model. Results carry their tags, and
`results.md` has a pass/fail count per tag.

## Real models: the `models` group

The other groups never call a model. This one checks that a model really works
through dex, at the smallest cost dex allows. The group's server runs the real
runner with effort `low`, at most 6 turns, a 300 s timeout and no skills.

Each model runs two flows:

- **model_tool_write**: "create answer.md containing 42". Passes when the task
  succeeds and dex serves the file.
- **model_question**: asks "Red or Blue?" through dex's `ask_user` tool. QA answers
  Blue; the model must write `choice.md` saying so.

Each comment ends with what the run cost (tokens when the runner reports them, and
dollars).

```bash
<python> -m utils.qa run models --models oc:local/splash-qwen3.8-flash-next-q8   # local: free
<python> -m utils.qa run models --models claude-haiku-4-5                        # ~$0.07 for both flows
<python> -m utils.qa run --tags models --models a,b,c                            # several models
```

Rules for the models group:

- Only run it when asked to test models, and only on the models named.
- Prefer local `oc:local/…` models. Use Claude's cheapest (Haiku) unless a
  particular Claude model is the point.
- It is never part of `all` or of a parallel QA run unless the request names models.
- The Claude credential comes from where dex-api takes it (`~/.zshrc` or
  `.env.claude`, as `scripts/run_api.py` reads it), and only this group's server
  gets it.

## It costs no tokens (models apart) and touches nothing of the operator's

Every QA server is started by the harness itself (`Server` in `utils/qa.py`):

- `DEX_FAKE_AGENT=1`. Tasks replay scripts and never call a model.
- Its own database `dex_qa_<group>` (dropped and made afresh; the harness refuses
  any other name), and a temporary workspace, assets and state directory.
- A port in 4400-4499, never 4317/4318. Each group searches its own block of 20,
  so groups started at once don't race.
- No remote sync (`DEX_REMOTE_CONFIG` points to a missing file), no startup grace.
- Stopped by its own PID; its temporary directories are removed.

So never run a flow against the operator's dex. Never point `QA_URL` at 4317 or
4318 (`qa_browser.mjs` refuses). Only the `models` group uses a real agent, and only
on the models named with `--models` (see below).

**Scripted runs.** A brief can carry a fenced `dex-fake` block, a JSON list of
steps the fake agent performs in order:

- `say`, `think`
- `write` + `body`
- `tool`, `sleep`
- `ask` + `options`
- `approval`
- `notes` (takes notes and live messages sent to the run)
- `start_task` {title, slug, thread, brief}
- `wait` (blocks until the subtasks finish; dex wakes it)
- `fail`

`script(...)` in `utils/qa.py` writes one. That is how the flows make dex block,
wake and fail on cue without a model. Briefs without the block get dex's default
fake run, which stops on a clarifying question.

## Running the whole suite as dex tasks (parallel)

Use this when asked to "run QA" in the `qa` project. The run is one task that
starts one task per group and aggregates. Every task only runs commands, so a
local model is enough (the project's model setting is local), and the run spends
no Claude tokens.

1. Pick a run directory: `~/.dex/qa/<YYYYMMDD-HHMM>/`.
2. Start four tasks with `start_task`, all in thread **QA runs**, one per group:
   - Slug `qa-<group>-<stamp>`.
   - Brief: "Run `<python> -m utils.qa run <group> --out <run dir>/<group>.json
     <your package dir>/results.json` from the qa skill and report the pass/fail lines
     it prints. Do not change any code." Writing into its own package is required:
     dex fails a task that leaves its package empty.
   - All four run at once.
   - To replay part of an earlier run, name the flows (`--tags`, `--only` or
     `--failed <earlier run dir>`) instead of a group. Start one task per group the
     selection touches; `utils.qa list` shows which group a flow is in.
   - Add a fifth task for `models` only when the request names models
     (`--models …`).
3. `wait_for_tasks` on all four.
4. Run `<python> -m utils.qa report <run dir> --out <your package dir>`. It writes
   `results.md` (a table: ✅/❌, group, flow, seconds, comment) and `results.json`
   (`{pass_rate, passed, total, results: [...], server_errors}`).
5. Your final message: the pass rate, every failing flow with its comment, and for
   each one a judgement (dex bug, flaky, or a flow to fix), with the evidence.
   Don't fix dex from a QA run. A fix is a separate power task, started only when
   the operator asks.

A group task that finds its group's file missing (its server did not start) still
reports. `run` records a failed `<group>_server` result with the server log's tail
instead of crashing.

## The flows

### core
- **health_and_settings**: `/api/health` answers. `auto_approve` and
  `task_concurrency` round-trip through `/api/settings`.
- **projects_and_threads**: creates project `qa-alpha` and a thread in it, then
  hides and unhides the thread.
- **chat_plan_confirm**:
  - The offline planner splits "the alpha, the beta and the gamma" into 3 tasks.
  - Confirming them into a thread runs at least 2 at once, and all succeed.
  - The thread gets a `tasks` message.
- **question_and_answer**: a run asks with options. The question is pending and
  the task is `awaiting_input`. `POST /answer` resumes it, and the run reads the
  answer.
- **state_writes_in_order**:
  - Eight runs ask at once, so each changes state twice within milliseconds.
  - Every row must then be stored as `awaiting_input`, as its events say.
  - Catches `runner.set_state`'s background writes landing out of order (see
    Known findings).
- **approvals**:
  - With auto-approve off, a run's approval waits. Allow continues the run, and
    Deny is reported to it.
  - With auto-approve on, nothing is asked.
- **note_to_running_task**: a message sent while it runs reaches the run at its
  next step (`task_message_delivered`), and the run repeats it.
- **cancel_resume_rerun**: Stop a running task, which is then `cancelled` and offers
  Resume and Re-run. Re-run makes attempt 2; Resume makes a follow-up.
- **event_log**:
  - The history is in strict `seq` order, starts with `task_created` and ends
    `succeeded`.
  - It has diff, tool and result events.
  - The written file is served by `/api/assets`.

### graph
- **subtasks_block_and_wake**: a task starts two subtasks in thread "QA parts" and
  waits. It becomes `blocked`, is woken when both finish, and succeeds. The family
  graph and its two `task_dependency` events show both subtasks.
- **failed_subtask**: a subtask fails with "boom". Its error is recorded, and the
  waiting parent is still woken and finishes.
- **subtree_pause_resume**: pausing a blocked family pauses its running children.
  Resuming carries them on, and the parent finishes.
- **prioritize**: with one slot busy, a task prioritized over an earlier one
  finishes first.
- **concurrency_ceiling**: 5 tasks with a ceiling of 2 never have more than 2
  running, and all succeed.

### recovery
- **restart_mid_run**: the QA server is stopped and started mid-run on the same
  database. The task carries on and succeeds.
- **packages**: a finished task's package is listed by `/api/packages` and its
  README is served.
- **live_stream**: `/api/events` streams the task's events (`task_created`,
  `task_state`, text, result) as they happen.

### browser (`qa_browser.mjs`, four Chromium contexts at once)
- **browser_chat_to_tasks**:
  - Type "sketch alpha, sketch beta and sketch gamma" on Home. A plan card
    offers 3 tasks; click **Run 3 tasks**.
  - All three start, at least two at once, and chips appear in Main.
- **browser_task_panel**:
  - The task pane's header has exactly three rows.
  - One open question card shows "Which colour?". Clicking **Blue** finishes the
    run, and the run read "Blue".
- **browser_stop_confirm**: Stop is red (`#dc2626`). Its modal's Cancel leaves the
  task running; **Stop task** cancels it.
- **browser_phone_back**:
  - At 390 px, ask for "phone task" in a new thread; the task opens full-screen.
  - Its ‹ steps back to the thread, and the task leaves the URL.
  - The browser's forward opens the same task again.

On a failed browser flow a screenshot is left at `<tmp>/qa-<flow>.png`.

### models (real agent; `--models` required)
- **model_tool_write[<model>]**: one Write tool call creates `answer.md` with 42.
  The task succeeds and the file is served.
- **model_question[<model>]**: `mcp__dex__ask_user` asks "Red or Blue?". The
  answer Blue resumes the run, and it writes `choice.md` with Blue.
- A failure's comment lists the tools the run used (with their paths) and its
  last words.
- Package files must be a kind dex counts as output (`.md`, not `.txt`). If a run
  writes nothing dex counts, dex fails it with "ended its turn without writing
  anything into its package".

## Adding a flow

An API flow is a function `def name(d: Dex) -> str` decorated with
`@flow("<group>", "<title>")` in `utils/qa.py`.

- It returns its comment: what it verified, with numbers.
- It fails with `check(cond, message)`. The message says what was seen, not just
  what was wanted.
- Between flows the harness cancels anything left unfinished and restores the
  settings (auto-approve on, concurrency 3), so a failure does not hold the queue.

A browser flow is an entry in `flows` in `qa_browser.mjs` plus a line in
`BROWSER_FLOWS`.

Keep every flow under a minute and free of real models.

## Known findings

- **state_writes_in_order fails** (1–5 of 8 tasks, every run so far). The cause:
  - `TaskRunner.set_state` persists each change through
    `asyncio.create_task(self._persist_state(...))`, and these writes are not ordered.
  - With running → awaiting_input a few ms apart, the "running" write can land last.
  - The row then says `running` while the event log and the live UI say
    `awaiting_input`. A reload or the API shows the wrong state, and so does
    anything that reads the row (the queue, notifications).
  - Fix: chain each persist after the previous one, per runner (a per-task lock, or
    one writer task fed by a queue).
